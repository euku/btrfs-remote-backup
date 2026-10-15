"""Local and canonical SSH destination backends.

The old implementation supported several mutually ambiguous SSH layouts and
sent shell commands such as ``sudo btrfs receive ...`` to the destination.  A
canonical SSH destination now opens a forced receiver with no remote command
and speaks :mod:`btrfs_remote_backup.core.protocol` on standard input/output.
The receiver owns the remote root path and all privileged Btrfs operations.

The local backend remains available and uses the same higher-level job,
retention, restore, and daemon interfaces.
"""

from __future__ import annotations

import logging
import os
import shlex
import shutil
from abc import ABC, abstractmethod
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from ..config import Destination, RetentionPolicy
from ..errors import RemoteError
from .btrfs import SubvolumeInfo, parse_subvolume_show
from .diskio import WriteMeter, open_write_meter
from .protocol import (
    ListedEntry,
    ProtocolError,
    decode_text,
    encode_path,
    fetch_argv,
    frame,
    parse_listing,
    parse_message,
    request_argv,
    validate_token,
)
from .runner import CompletedCommand, Runner
from .snapshots import Snapshot, is_snapshot_name, parse_timestamp
from .space import DestinationSpace, parse_filesystem_usage, parse_space_fields, save_space

log = logging.getLogger(__name__)

RECEIVER_PROTOCOL = "BRB/1"

# Version of ``remote/btrfs-remote-backup-helper`` this release is built for.
# A helper older than this works but lacks improvements: the user is warned.
EXPECTED_HELPER_VERSION = "1.4.0"
# Oldest helper that is still safe to use.  Raise this when a change to the
# helper or the protocol is critical or breaking; backups then stop until the
# remote setup is run again.  A helper that reports no version is 1.0.0.
# Helpers before 1.2.1 could not parse the tab-indented `btrfs subvolume show`
# output: they listed no snapshots and failed every receive after the transfer.
# Helpers before 1.2.2 could prune the newest snapshot (the latest backup and
# the next send parent), e.g. from the daily prune timer while the client was
# offline for longer than the policy covers.
MINIMUM_HELPER_VERSION = "1.2.2"
LEGACY_HELPER_VERSION = "1.0.0"
# First helper with LIST and ARCHIVE: browsing and restoring single files.
# Older helpers still back up; only file restore needs the update.
FILE_ACCESS_HELPER_VERSION = "1.3.0"
_UPDATE_HINT = "run the remote setup again to update the helper"

# Must match ``ReadWritePaths`` of the daemon unit (data/systemd and install.sh).
# ``ProtectSystem=strict`` makes everything else read-only for the daemon, even
# though it runs as root, so a local destination elsewhere fails with EROFS.
DAEMON_WRITABLE_PATHS = (
    Path("/var/lib/btrfs-remote-backup"),
    Path("/run"),
    Path("/mnt"),
    Path("/media"),
    Path("/home"),
)
# Set by the daemon unit.  INVOCATION_ID would not do: desktop sessions run
# terminals and apps as systemd user units, outside the daemon's sandbox.
DAEMON_ENV = "BTRFS_REMOTE_BACKUP_DAEMON"
_READ_ONLY_HINT = (
    "mount the disk below /mnt or /media, or allow the path with "
    "'systemctl edit btrfs-remote-backup-daemon' "
    "([Service] ReadWritePaths={path}) and restart the daemon"
)


def _nearest_existing(path: Path) -> Path:
    while not path.exists() and path != path.parent:
        path = path.parent
    return path


def local_write_problems(
    path: Path,
    *,
    in_daemon: bool | None = None,
    tree: Path | None = None,
    statvfs: Callable[[Path], os.statvfs_result] | None = None,
) -> tuple[list[str], list[str]]:
    """Explain why the daemon could not write below ``path``.

    Returns ``(errors, warnings)``; each is a single line, cause first, then
    the fix, because status summaries show only the first line.  Ownership is
    no problem: the daemon keeps ``CAP_DAC_OVERRIDE`` because btrfs receive
    must write into the user-owned directories it recreates.
    ``tree`` is the directory the hints tell the user to fix (default ``path``).
    """
    if in_daemon is None:
        in_daemon = os.environ.get(DAEMON_ENV) == "1"
    errors: list[str] = []
    warnings: list[str] = []
    existing = _nearest_existing(path)
    try:
        read_only = bool((statvfs or os.statvfs)(existing).f_flag & os.ST_RDONLY)
    except OSError:
        read_only = False
    if read_only:
        where = "for the backup daemon" if in_daemon else "(read-only mount)"
        errors.append(
            f"destination {existing} is read-only {where}; "
            + _READ_ONLY_HINT.format(path=tree or path)
        )
    elif not in_daemon and not any(
        path.is_relative_to(allowed) for allowed in DAEMON_WRITABLE_PATHS
    ):
        # Outside the daemon (CLI check, setup) the sandbox is not visible.
        warnings.append(
            f"destination {path} is outside the daemon's writable paths "
            f"({', '.join(str(p) for p in DAEMON_WRITABLE_PATHS)}); backups will fail "
            "as read-only unless you " + _READ_ONLY_HINT.format(path=tree or path)
        )
    return errors, warnings


def parse_helper_version(value: str) -> tuple[int, ...] | None:
    parts = value.split(".")
    if not 1 <= len(parts) <= 3 or not all(part.isdigit() for part in parts):
        return None
    return tuple(int(part) for part in parts) + (0,) * (3 - len(parts))


def check_helper_version(reported: str | None) -> list[str]:
    """Compare the remote helper version; return warnings or raise if breaking."""
    version = reported or LEGACY_HELPER_VERSION
    parsed = parse_helper_version(version)
    if parsed is None:
        raise RemoteError(f"remote helper reports an invalid version {version!r}; {_UPDATE_HINT}")
    minimum = parse_helper_version(MINIMUM_HELPER_VERSION)
    expected = parse_helper_version(EXPECTED_HELPER_VERSION)
    assert minimum is not None and expected is not None
    if parsed < minimum:
        raise RemoteError(
            f"remote helper version {version} is too old (required: "
            f"{MINIMUM_HELPER_VERSION} or newer); {_UPDATE_HINT}"
        )
    if parsed[0] > expected[0]:
        raise RemoteError(
            f"remote helper version {version} is newer than this application "
            f"supports ({EXPECTED_HELPER_VERSION}); update btrfs-remote-backup"
        )
    if parsed < expected:
        return [
            f"remote helper version {version} is outdated (current: "
            f"{EXPECTED_HELPER_VERSION}); {_UPDATE_HINT}"
        ]
    return []


def describe_destination(config: Destination) -> str:
    """``ssh://user@host:port/path`` or ``local:/path``."""
    if config.is_remote:
        user = f"{config.user}@" if config.user else ""
        return f"ssh://{user}{config.host}:{config.port}{config.path}"
    return f"local:{config.path}"


class DestinationBackend(ABC):
    """Operations shared by local and remote destinations."""

    def __init__(
        self, config: Destination, runner: Runner, *, space_cache: Path | None = None
    ) -> None:
        self.config = config
        self.runner = runner
        self._can_decompress: bool | None = None
        #: Free space as the destination last reported it (see core/space.py).
        self.space: DestinationSpace | None = None
        #: Where reported figures are cached for the status displays.
        self.space_cache = space_cache

    def _record_space(self, space: DestinationSpace) -> None:
        self.space = space
        if self.space_cache is not None:
            save_space(self.space_cache, self.describe(), space)

    def refresh_space(self) -> None:
        """Measure the destination's space at the end of an action.

        A no-op where the destination reports it by itself (the SSH receiver
        sends a SPACE frame with its responses).
        """
        return

    @property
    def can_compress(self) -> bool:
        return bool(self._can_decompress)

    @property
    def root(self) -> Path:
        return self.config.path

    def source_dir(self, source_name: str) -> Path:
        return self.root / source_name

    def transfer_dir(self, source_name: str) -> Path:
        return self.source_dir(source_name) / "incoming"

    @abstractmethod
    def exec(
        self, argv: list[str], *, check: bool = True, mutating: bool = True
    ) -> CompletedCommand:
        """Run a backend operation.

        The SSH implementation intentionally rejects arbitrary argv values;
        this method remains part of the backend interface for the local backend
        and for diagnostics.
        """

    @abstractmethod
    def receive_argv(self, target: Path, *, compressed: bool = False) -> list[str]:
        """Return the final receive stage argv."""

    def receive_preamble(
        self,
        source_name: str,
        snapshot_name: str,
        source_uuid: str | None,
        *,
        compressed: bool = False,
    ) -> str | None:
        """Optional protocol header to prepend to a receive stream."""
        del source_name, snapshot_name, source_uuid, compressed
        return None

    def write_meter(self) -> WriteMeter | None:
        """Measures what reaches the destination disk, where it is visible.

        A remote disk is not; there the stream rate is all the client sees.
        """
        return None

    def send_argv(self, source_name: str, snapshot_name: str) -> list[str]:
        """Return a stream-producing argv for restore.

        Local destinations use the normal Btrfs command.  SSH destinations
        override this with a framed read-only request.
        """
        return ["btrfs", "send", str(self.source_dir(source_name) / snapshot_name)]

    def validate_setup(self) -> list[str]:
        return []

    def test_command_line(self) -> str:
        return "true"

    def check_reachable(self) -> list[str]:
        warnings = self.validate_setup()
        result = self.exec(["true"], check=False, mutating=False)
        if not result.ok:
            raise RemoteError(
                f"destination not reachable: {self.describe()}\n"
                f"{(result.stderr or '').strip()}"
            )
        self._can_decompress = self.probe_compression()
        self.refresh_space()
        return warnings

    def probe_compression(self) -> bool:
        return True

    def describe(self) -> str:
        return describe_destination(self.config)

    def ensure_dirs(self, source_name: str) -> None:
        self.exec(
            ["mkdir", "-p", str(self.source_dir(source_name)), str(self.transfer_dir(source_name))]
        )

    def list_snapshot_names(self, source_name: str) -> list[str]:
        result = self.exec(
            ["ls", "-1", str(self.source_dir(source_name))],
            check=False,
            mutating=False,
        )
        self.refresh_space()
        if not result.ok:
            return []
        return [name for name in result.lines() if is_snapshot_name(name)]

    def list_snapshots(self, source_name: str) -> list[Snapshot]:
        snapshots: list[Snapshot] = []
        for name in self.list_snapshot_names(source_name):
            created = parse_timestamp(name)
            if created is None:
                continue
            path = self.source_dir(source_name) / name
            snapshots.append(
                Snapshot(
                    source=source_name,
                    name=name,
                    created=created,
                    path=path,
                    uuid=self.received_uuid(path),
                    location="remote" if self.config.is_remote else "destination",
                )
            )
        return snapshots

    def _show(self, path: Path) -> SubvolumeInfo | None:
        result = self.exec(
            ["btrfs", "subvolume", "show", str(path)], check=False, mutating=False
        )
        if not result.ok:
            return None
        try:
            return parse_subvolume_show(result.stdout, path)
        except Exception:  # noqa: BLE001 - malformed remote metadata is unusable
            log.debug("could not parse subvolume show for %s", path)
            return None

    def received_uuid(self, path: Path) -> str | None:
        info = self._show(path)
        return info.identity_uuid() if info else None

    def strict_received_uuid(self, path: Path) -> str | None:
        info = self._show(path)
        return info.received_uuid if info else None

    def clean_transfer_dir(self, source_name: str) -> None:
        """Remove stale receive transactions."""
        temp = self.transfer_dir(source_name)
        listing = self.exec(["ls", "-1", str(temp)], check=False, mutating=False)
        if not listing.ok:
            return
        for entry in listing.lines():
            self.exec(["btrfs", "subvolume", "delete", str(temp / entry)], check=False)

    def finalize(self, temp_path: Path, final_path: Path) -> None:
        """Publish a received subvolume while preserving ``received_uuid``."""
        self.exec(
            ["btrfs", "subvolume", "snapshot", "-r", str(temp_path), str(final_path)]
        )
        self.exec(["btrfs", "subvolume", "delete", str(temp_path)])
        if self.runner.dry_run:
            return
        if self.strict_received_uuid(final_path) is None:
            raise RemoteError(
                f"finalized snapshot {final_path} has no received_uuid; "
                "future incremental sends would fail"
            )
        self.refresh_space()

    def delete_snapshot(self, path: Path) -> None:
        self.exec(["btrfs", "subvolume", "delete", str(path)])

    def prune_source(
        self,
        source_name: str,
        policy: RetentionPolicy,
        now,
        *,
        protected: set[str] | None = None,
    ) -> tuple[str, ...]:
        """Apply retention; SSH overrides this with a policy-only request."""
        from .retention import plan_retention

        plan = plan_retention(
            self.list_snapshots(source_name), policy, now, protected=protected or set()
        )
        for snapshot in plan.delete:
            self.delete_snapshot(snapshot.path)
        if plan.delete:
            self.refresh_space()
        return tuple(snapshot.name for snapshot in plan.delete)

    def set_retention(self, policy: RetentionPolicy) -> None:
        """Persist a validated policy on the destination."""
        del policy


class LocalDestination(DestinationBackend):
    """A locally attached Btrfs destination."""

    def exec(
        self, argv: list[str], *, check: bool = True, mutating: bool = True
    ) -> CompletedCommand:
        return self.runner.run(argv, check=check, mutating=mutating)

    def receive_argv(self, target: Path, *, compressed: bool = False) -> list[str]:
        plain = ["btrfs", "receive", str(target)]
        if not compressed:
            return plain
        return ["sh", "-c", f"zstd -d -c | {shlex.join(plain)}"]

    def probe_compression(self) -> bool:
        return shutil.which("zstd") is not None

    def refresh_space(self) -> None:
        # Read-only, so it also runs in a dry run (`list`, `check`).  Best
        # effort: an unmounted or non-Btrfs path just keeps the last figures.
        result = self.exec(
            ["btrfs", "filesystem", "usage", "-b", str(self.root)], check=False, mutating=False
        )
        figures = parse_filesystem_usage(result.stdout) if result.ok else None
        if figures is None:
            log.debug("no filesystem usage for %s: %s", self.root, (result.stderr or "").strip())
            return
        size, used, avail = figures
        self._record_space(DestinationSpace(size, used, avail, datetime.now()))

    def write_meter(self) -> WriteMeter | None:
        if self.runner.dry_run:
            return None
        # Resolved, so a symlinked destination path finds the mount it is on.
        return open_write_meter(self.config.path.resolve())

    def validate_setup(self) -> list[str]:
        path = self.config.path
        if not path.exists():
            raise RemoteError(
                "destination configuration is invalid:\n"
                f"- Destination Path does not exist: {path}\n"
                "  Is the target filesystem mounted?"
            )
        if not path.is_dir():
            raise RemoteError(
                "destination configuration is invalid:\n"
                f"- Destination Path is not a directory: {path}"
            )
        # Only warnings: restore reads from a destination the daemon cannot
        # write to.  A backup fails in ensure_dirs with the same explanation.
        errors, warnings = local_write_problems(path)
        return errors + warnings

    def ensure_dirs(self, source_name: str) -> None:
        target = self.transfer_dir(source_name)
        result = self.exec(
            ["mkdir", "-p", str(self.source_dir(source_name)), str(target)], check=False
        )
        if result.ok:
            return
        # mkdir's own message ("Read-only file system") is localized and buried
        # below the command line; name the cause and the fix instead.
        errors, _warnings = local_write_problems(target, tree=self.root)
        detail = (result.stderr or "").strip()
        if errors:
            raise RemoteError(f"{errors[0]}\n{detail}".rstrip())
        raise RemoteError(f"cannot create {target}: {detail or 'mkdir failed'}")


class SshDestination(DestinationBackend):
    """A destination reached through the canonical forced receiver."""

    def __init__(
        self, config: Destination, runner: Runner, *, space_cache: Path | None = None
    ) -> None:
        super().__init__(config, runner, space_cache=space_cache)
        self.protocol_version: str | None = None
        self.receiver_capabilities: set[str] = set()
        self.helper_version: str | None = None
        self._inventory_cache: dict[str, list[Snapshot]] = {}
        self._file_access = False

    def ssh_base(self) -> list[str]:
        cfg = self.config
        argv = [
            "ssh",
            "-T",
            "-p",
            str(cfg.port),
            "-o",
            "BatchMode=yes",
            "-o",
            "RequestTTY=no",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "ServerAliveInterval=30",
            "-o",
            "ServerAliveCountMax=3",
            "-o",
            "StrictHostKeyChecking=yes",
        ]
        if cfg.known_hosts:
            argv += ["-o", f"UserKnownHostsFile={cfg.known_hosts}"]
        if cfg.key:
            argv += ["-i", str(cfg.key)]
        target = f"{cfg.user}@{cfg.host}" if cfg.user else str(cfg.host)
        argv.append(target)
        return argv

    def _run_request(
        self,
        header: str,
        *,
        check: bool = True,
        input_text: str | None = None,
    ) -> list:
        """Send one non-stream request to the forced receiver."""
        try:
            # A request has no remote command.  ``input_text`` is used for the
            # receive header only in tests/diagnostics; normal RECEIVE streams
            # use the pipeline prefix stage instead.
            payload = header + "\n" if input_text is None else input_text
            result = self.runner.run(
                self.ssh_base(),
                check=False,
                input_text=payload,
                mutating=False,
            )
        except Exception as exc:  # noqa: BLE001
            if check:
                raise RemoteError(f"destination request failed: {self.describe()}: {exc}") from exc
            return []
        if not result.ok:
            if check:
                raise RemoteError(
                    f"destination request failed: {self.describe()}\n"
                    f"{(result.stderr or '').strip()}"
                )
            return []
        messages = []
        for line in result.stdout.splitlines():
            try:
                messages.append(parse_message(line))
            except ProtocolError as exc:
                if line.strip():
                    raise RemoteError(f"invalid receiver response: {exc}") from exc
        # Helpers since 1.4.0 end every line-based response with the space
        # left on the backup filesystem; older ones simply send none.
        for message in messages:
            if message.kind == "SPACE":
                space = parse_space_fields(message.fields, datetime.now())
                if space is not None:
                    self._record_space(space)
        for message in messages:
            if message.kind == "ERROR":
                if not message.fields:
                    detail = "receiver error"
                else:
                    try:
                        detail = decode_text(message.fields[-1])
                    except ProtocolError:
                        detail = message.fields[-1]
                if check:
                    raise RemoteError(detail)
                return []
        return messages

    @staticmethod
    def _ok(messages: list, operation: str) -> list:
        if not messages or messages[0].kind not in {"OK", operation}:
            raise RemoteError(f"receiver did not acknowledge {operation}")
        return messages

    def _inventory(self, source_name: str) -> list[Snapshot]:
        source_name = validate_token(source_name, "source name")
        messages = self._run_request(frame("INVENTORY", source_name))
        snapshots: list[Snapshot] = []
        for message in messages:
            if message.kind != "SNAPSHOT":
                continue
            # SNAPSHOT name uuid received_uuid created(optional)
            if len(message.fields) < 3:
                raise RemoteError("receiver returned an incomplete snapshot record")
            name, uuid, received = message.fields[:3]
            created = parse_timestamp(name)
            if created is None:
                continue
            identity = received if received not in {"", "-"} else uuid
            snapshots.append(
                Snapshot(
                    source=source_name,
                    name=name,
                    created=created,
                    path=self.source_dir(source_name) / name,
                    uuid=identity,
                    location="remote",
                )
            )
        self._inventory_cache[source_name] = snapshots
        return snapshots

    def _path_identity(self, path: Path) -> tuple[str, str]:
        try:
            relative = path.relative_to(self.root)
        except ValueError as exc:
            raise RemoteError(f"remote path is outside configured destination: {path}") from exc
        parts = relative.parts
        if len(parts) != 2:
            raise RemoteError(f"remote path is not a final snapshot: {path}")
        source, name = parts
        validate_token(source, "source name")
        validate_token(name, "snapshot name")
        return source, name

    def _stat(self, source_name: str, name: str) -> SubvolumeInfo | None:
        messages = self._run_request(
            frame(
                "STAT",
                validate_token(source_name, "source name"),
                validate_token(name, "snapshot name"),
            ),
            check=False,
        )
        for message in messages:
            if message.kind == "STAT" and len(message.fields) >= 2:
                uuid, received = message.fields[:2]
                return SubvolumeInfo(
                    path=self.source_dir(source_name) / name,
                    uuid=uuid,
                    received_uuid=None if received in {"", "-"} else received,
                    read_only=True,
                )
        return None

    # ---- canonical backend operations ----------------------------------

    def validate_setup(self) -> list[str]:
        cfg = self.config
        problems: list[str] = []
        if not cfg.host:
            problems.append("Remote Host is not set")
        if not 0 < cfg.port < 65536:
            problems.append(f"SSH Port is invalid: {cfg.port}")
        if not cfg.user:
            problems.append("SSH User is not set")
        if cfg.key is None:
            problems.append("SSH Key Path is not set")
        elif not cfg.key.expanduser().is_file():
            problems.append(f"SSH Key Path does not exist: {cfg.key.expanduser()}")
        if cfg.known_hosts is not None and not cfg.known_hosts.parent.exists():
            problems.append(f"SSH known-hosts parent does not exist: {cfg.known_hosts.parent}")
        if problems:
            raise RemoteError(
                "destination configuration is invalid:\n"
                + "\n".join(f"- {problem}" for problem in problems)
            )
        return []

    def check_reachable(self) -> list[str]:
        warnings = self.validate_setup()
        messages = self._run_request(frame("HELLO"))
        hello = next((message for message in messages if message.kind == "HELLO"), None)
        if hello is None:
            raise RemoteError("receiver did not return a HELLO response")
        reported_version = hello.fields[0] if hello.fields else "1"
        self.protocol_version = RECEIVER_PROTOCOL
        if reported_version not in {"1", RECEIVER_PROTOCOL}:
            raise RemoteError(
                f"receiver protocol {self.protocol_version!r} is incompatible; "
                "run setup again"
            )
        if len(hello.fields) > 1:
            self.receiver_capabilities = set(hello.fields[1].split(",")) - {"", "-"}
        self._can_decompress = "zstd" in self.receiver_capabilities
        self.helper_version = hello.fields[2] if len(hello.fields) > 2 else None
        return warnings + check_helper_version(self.helper_version)

    def test_command_line(self) -> str:
        # There is intentionally no remote command.  The receiver is selected
        # by the forced key and consumes a HELLO frame on stdin.
        return shlex.join(self.ssh_base())

    def exec(
        self, argv: list[str], *, check: bool = True, mutating: bool = True
    ) -> CompletedCommand:
        """Reject arbitrary remote commands.

        Keeping an explicit method makes accidental reintroduction of
        ``ssh ... 'sudo btrfs ...'`` fail loudly in tests and in production.
        Callers must use a named protocol operation below.
        """
        del mutating
        message = "raw remote commands are disabled; use the receiver protocol"
        if check:
            raise RemoteError(f"{message}: {shlex.join(argv)}")
        return CompletedCommand(list(argv), 1, "", message)

    def receive_argv(self, target: Path, *, compressed: bool = False) -> list[str]:
        del target, compressed
        return self.ssh_base()

    def receive_preamble(
        self,
        source_name: str,
        snapshot_name: str,
        source_uuid: str | None,
        *,
        compressed: bool = False,
    ) -> str:
        return frame(
            "RECEIVE",
            validate_token(source_name, "source name"),
            validate_token(snapshot_name, "snapshot name"),
            validate_token(source_uuid or "unknown", "source UUID"),
            "zstd" if compressed else "none",
        )

    def send_argv(self, source_name: str, snapshot_name: str) -> list[str]:
        header = frame(
            "SEND",
            validate_token(source_name, "source name"),
            validate_token(snapshot_name, "snapshot name"),
        )
        return request_argv(header, self.ssh_base())

    # ---- single files (restore) -----------------------------------------

    def require_file_access(self) -> None:
        """Make sure the receiver has LIST and ARCHIVE.

        Decided by the version HELLO reports, not by the error an older
        helper gives: depending on the path that would be "unsupported
        operation" or "invalid protocol field".  Remembered once it passed, so
        browsing does not repeat the HELLO on every directory.
        """
        if self._file_access:
            return
        self.check_reachable()
        version = self.helper_version or LEGACY_HELPER_VERSION
        parsed = parse_helper_version(version)
        required = parse_helper_version(FILE_ACCESS_HELPER_VERSION)
        assert required is not None
        if parsed is None or parsed < required:
            raise RemoteError(
                f"remote helper version {version} cannot browse or restore single files "
                f"(required: {FILE_ACCESS_HELPER_VERSION} or newer); {_UPDATE_HINT}"
            )
        self._file_access = True

    def list_directory(
        self, source_name: str, snapshot_name: str, relative: str
    ) -> list[ListedEntry]:
        """List one directory of a snapshot (``relative`` normalized, "" = root)."""
        self.require_file_access()
        request = frame(
            "LIST",
            validate_token(source_name, "source name"),
            validate_token(snapshot_name, "snapshot name"),
            encode_path(relative),
        )
        messages = self._run_request(request)
        if not messages or messages[-1].kind != "END":
            raise RemoteError("receiver returned an incomplete directory listing")
        chunks = [m.fields[0] for m in messages if m.kind == "DATA" and len(m.fields) == 1]
        try:
            return parse_listing(chunks)
        except ProtocolError as exc:
            raise RemoteError(f"invalid receiver response: {exc}") from exc

    def archive_argv(self, source_name: str, snapshot_name: str, relative: str) -> list[str]:
        """Argv emitting a tar stream of one file or directory of a snapshot."""
        self.require_file_access()
        header = frame(
            "ARCHIVE",
            validate_token(source_name, "source name"),
            validate_token(snapshot_name, "snapshot name"),
            encode_path(relative),
        )
        return fetch_argv(header, self.ssh_base(), "ARCHIVE")

    def ensure_dirs(self, source_name: str) -> None:
        request = frame("PREPARE", validate_token(source_name, "source name"))
        self._ok(self._run_request(request), "PREPARE")

    def clean_transfer_dir(self, source_name: str) -> None:
        request = frame("RECOVER", validate_token(source_name, "source name"))
        self._ok(self._run_request(request), "RECOVER")

    def list_snapshot_names(self, source_name: str) -> list[str]:
        return [snapshot.name for snapshot in self._inventory(source_name)]

    def list_snapshots(self, source_name: str) -> list[Snapshot]:
        inventory = self._inventory(source_name)
        return sorted(inventory, key=lambda snapshot: snapshot.created, reverse=True)

    def received_uuid(self, path: Path) -> str | None:
        source, name = self._path_identity(path)
        info = self._stat(source, name)
        return info.identity_uuid() if info else None

    def strict_received_uuid(self, path: Path) -> str | None:
        source, name = self._path_identity(path)
        info = self._stat(source, name)
        return info.received_uuid if info else None

    def finalize(self, temp_path: Path, final_path: Path) -> None:
        """The receiver finalizes RECEIVE before returning its response."""
        del temp_path
        if self.runner.dry_run:
            return
        source, name = self._path_identity(final_path)
        info = self._stat(source, name)
        if info is None or info.received_uuid is None:
            raise RemoteError(
                f"receiver did not publish {final_path} with received_uuid"
            )

    def set_retention(self, policy: RetentionPolicy) -> None:
        values = [
            str(policy.keep_all_hours),
            str(policy.keep_hourly),
            str(policy.keep_daily),
            str(policy.keep_weekly),
            str(policy.keep_monthly),
            str(policy.keep_yearly),
        ]
        self._ok(self._run_request(frame("SET_RETENTION", *values)), "SET_RETENTION")

    def prune_source(
        self,
        source_name: str,
        policy: RetentionPolicy,
        now,
        *,
        protected: set[str] | None = None,
    ) -> tuple[str, ...]:
        del now, protected
        self.set_retention(policy)
        before = {snapshot.name for snapshot in self._inventory(source_name)}
        request = frame("PRUNE", validate_token(source_name, "source name"))
        self._ok(self._run_request(request), "PRUNE")
        after = {snapshot.name for snapshot in self._inventory(source_name)}
        return tuple(sorted(before - after))

    def delete_snapshot(self, path: Path) -> None:
        raise RemoteError(
            "individual remote deletion is disabled; apply the retention policy through prune"
        )

    def probe_compression(self) -> bool:
        # HELLO is the only capability probe.  ``check_reachable`` parses it;
        # this fallback is kept for callers that explicitly ask before check.
        return "zstd" in self.receiver_capabilities


def make_destination(
    config: Destination, runner: Runner, *, space_cache: Path | None = None
) -> DestinationBackend:
    """``space_cache``: file that keeps the space the destination reports
    (:func:`core.space.space_cache_path`); None keeps it in memory only."""
    if config.type == "local":
        return LocalDestination(config, runner, space_cache=space_cache)
    return SshDestination(config, runner, space_cache=space_cache)
