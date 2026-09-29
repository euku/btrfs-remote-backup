"""Access to the backup destination.

Two backends implement the same small interface:

* :class:`SshDestination` -- a remote Btrfs filesystem reached over SSH;
* :class:`LocalDestination` -- a locally attached Btrfs filesystem, which the
  original script supported only via a commented-out ``eval``.

Remote commands are always built as argument lists and joined with
``shlex.join`` exactly once, at the SSH boundary.  Nothing is ever interpolated
into a command string by hand.
"""

from __future__ import annotations

import logging
import shlex
from abc import ABC, abstractmethod
from pathlib import Path

from ..config import Destination
from ..errors import RemoteError
from .btrfs import SubvolumeInfo, parse_subvolume_show
from .runner import CompletedCommand, Runner
from .snapshots import Snapshot, is_snapshot_name, parse_timestamp

log = logging.getLogger(__name__)


class DestinationBackend(ABC):
    """Operations the backup job needs from a destination."""

    def __init__(self, config: Destination, runner: Runner) -> None:
        self.config = config
        self.runner = runner

    @property
    def root(self) -> Path:
        return self.config.path

    def source_dir(self, source_name: str) -> Path:
        return self.root / source_name

    def transfer_dir(self, source_name: str) -> Path:
        return self.source_dir(source_name) / "transfer"

    @abstractmethod
    def exec(
        self, argv: list[str], *, check: bool = True, mutating: bool = True
    ) -> CompletedCommand:
        """Run a privileged command on the destination host."""

    @abstractmethod
    def receive_argv(self, target: Path) -> list[str]:
        """Argv for the receiving end of the send pipeline."""

    # ---- shared, backend-independent operations -------------------------

    def validate_setup(self) -> list[str]:
        """Validate the locally checkable destination parameters.

        Returns non-fatal warnings; raises :class:`RemoteError` describing
        *all* problems when the configuration cannot possibly work.  Backends
        override this -- the base class has nothing local to check.
        """
        return []

    def test_command_line(self) -> str:
        """The shell command equivalent to the connection check.

        Shown to the user so the connection can be verified externally.
        """
        return "true"

    def check_reachable(self) -> list[str]:
        """Validate setup and reachability; returns non-fatal warnings."""
        warnings = self.validate_setup()
        for warning in warnings:
            log.warning("destination: %s", warning)
        result = self.exec(["true"], check=False, mutating=False)
        if not result.ok:
            raise RemoteError(
                f"destination not reachable: {self.describe()}\n{result.stderr.strip()}"
            )
        return warnings

    def describe(self) -> str:
        if self.config.is_remote:
            user = f"{self.config.user}@" if self.config.user else ""
            return f"ssh://{user}{self.config.host}:{self.config.port}{self.root}"
        return f"local:{self.root}"

    def ensure_dirs(self, source_name: str) -> None:
        self.exec(
            [
                "mkdir",
                "-p",
                str(self.source_dir(source_name)),
                str(self.transfer_dir(source_name)),
            ]
        )

    def list_snapshot_names(self, source_name: str) -> list[str]:
        result = self.exec(
            ["ls", "-1", str(self.source_dir(source_name))],
            check=False,
            mutating=False,
        )
        if not result.ok:
            return []
        return [name for name in result.lines() if is_snapshot_name(name)]

    def list_snapshots(self, source_name: str) -> list[Snapshot]:
        """Inventory the destination, resolving each snapshot's received UUID."""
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
        except Exception:  # noqa: BLE001 - unparsable output is simply unusable
            log.debug("could not parse remote subvolume show for %s", path)
            return None

    def received_uuid(self, path: Path) -> str | None:
        """Identity used for parent matching (see ``SubvolumeInfo.identity_uuid``)."""
        info = self._show(path)
        return info.identity_uuid() if info else None

    def strict_received_uuid(self, path: Path) -> str | None:
        """The literal ``Received UUID`` field, or ``None`` if unset.

        Used as a post-condition after finalizing: a destination snapshot that
        lost its received_uuid cannot serve as an incremental parent, and the
        next run would silently fall back to a full send.
        """
        info = self._show(path)
        return info.received_uuid if info else None

    def clean_transfer_dir(self, source_name: str) -> None:
        """Remove leftovers from an interrupted previous run."""
        temp = self.transfer_dir(source_name)
        listing = self.exec(["ls", "-1", str(temp)], check=False, mutating=False)
        if not listing.ok:
            return
        for entry in listing.lines():
            stale = temp / entry
            log.warning("removing stale transfer leftover %s", stale)
            deleted = self.exec(
                ["btrfs", "subvolume", "delete", str(stale)], check=False
            )
            if not deleted.ok:
                self.exec(["rm", "-rf", str(stale)], check=False)

    def finalize(self, temp_path: Path, final_path: Path) -> None:
        """Move a received subvolume into its final place.

        A received read-only subvolume cannot simply be renamed without losing
        ``received_uuid``, which would break the next incremental send.  Taking
        a fresh read-only snapshot of it and deleting the original preserves the
        UUID -- this is the same workaround the shell script used, kept here
        with an added post-condition check.
        """
        self.exec(
            ["btrfs", "subvolume", "snapshot", "-r", str(temp_path), str(final_path)]
        )
        self.exec(["btrfs", "subvolume", "delete", str(temp_path)])
        if self.runner.dry_run:
            # Nothing was actually transferred, so there is no subvolume to verify.
            return
        if self.strict_received_uuid(final_path) is None:
            raise RemoteError(
                f"finalized snapshot {final_path} has no received_uuid; "
                "future incremental sends would fail"
            )

    def delete_snapshot(self, path: Path) -> None:
        self.exec(["btrfs", "subvolume", "delete", str(path)])


class LocalDestination(DestinationBackend):
    """A locally attached Btrfs destination."""

    def exec(
        self, argv: list[str], *, check: bool = True, mutating: bool = True
    ) -> CompletedCommand:
        return self.runner.run(argv, check=check, mutating=mutating)

    def receive_argv(self, target: Path) -> list[str]:
        return ["btrfs", "receive", str(target)]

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
        return []


class SshDestination(DestinationBackend):
    """A remote Btrfs destination reached over SSH."""

    def ssh_base(self) -> list[str]:
        cfg = self.config
        argv = [
            "ssh",
            "-p",
            str(cfg.port),
            "-o",
            "BatchMode=yes",
            "-o",
            "ServerAliveInterval=30",
        ]
        if cfg.key:
            argv += ["-i", str(cfg.key)]
        target = f"{cfg.user}@{cfg.host}" if cfg.user else str(cfg.host)
        argv.append(target)
        return argv

    def _wrap(self, argv: list[str]) -> list[str]:
        """Wrap a remote argv for execution on the destination host.

        When a helper is configured the backup key is expected to be locked to
        it (``command="…/btrfs-remote-backup-helper"`` in ``authorized_keys``,
        exactly as ``remote/setup-remote.sh`` provisions it).  sshd then runs
        the helper itself and hands it our command line via
        ``SSH_ORIGINAL_COMMAND`` -- so the command we send must be the bare
        verb set the helper understands.  Prepending the helper path here
        would make the helper reject its own path as an unsupported verb.

        Without a helper we fall back to ``sudo`` in front of privileged
        btrfs commands, matching the script's behaviour.
        """
        if self.config.helper:
            return argv
        if argv and argv[0] in ("btrfs", "mkdir", "rm"):
            return ["sudo", "-n", *argv]
        return argv

    def exec(
        self, argv: list[str], *, check: bool = True, mutating: bool = True
    ) -> CompletedCommand:
        remote = shlex.join(self._wrap(argv))
        return self.runner.run(
            [*self.ssh_base(), remote], check=check, mutating=mutating
        )

    def receive_argv(self, target: Path) -> list[str]:
        remote = shlex.join(self._wrap(["btrfs", "receive", str(target)]))
        return [*self.ssh_base(), remote]

    def test_command_line(self) -> str:
        remote = shlex.join(self._wrap(["true"]))
        return shlex.join([*self.ssh_base(), remote])

    def validate_setup(self) -> list[str]:
        """Validate every locally checkable parameter of the destination.

        Raises :class:`RemoteError` listing all problems at once, so the user
        fixes them in one pass instead of discovering them one by one.  The
        remote path and helper location cannot be checked from here -- that
        is what the reachability check is for.
        """
        cfg = self.config
        problems: list[str] = []
        warnings: list[str] = []

        if not cfg.host:
            problems.append("Remote Host is not set")
        if not 0 < cfg.port < 65536:
            problems.append(f"SSH Port is invalid: {cfg.port}")
        if not cfg.user and not cfg.key:
            problems.append(
                "SSH User and SSH Key Path are both empty -- the connection "
                "would silently fall back to the local username and default "
                "identities, which cannot be the intended backup account"
            )
        if cfg.key is not None:
            key = cfg.key.expanduser()
            if not key.exists():
                problems.append(f"SSH Key Path does not exist: {key}")
            elif not key.is_file():
                problems.append(f"SSH Key Path is not a file: {key}")
            elif not key.with_name(key.name + ".pub").exists():
                warnings.append(
                    f"public key {key}.pub not found -- it is needed to set "
                    "up the remote authorized_keys entry"
                )
        if cfg.helper and not Path(cfg.helper).is_absolute():
            problems.append(
                f"Remote Helper Path must be an absolute path: {cfg.helper}"
            )

        if problems:
            raise RemoteError(
                "destination configuration is invalid:\n"
                + "\n".join(f"- {problem}" for problem in problems)
            )
        return warnings


def make_destination(config: Destination, runner: Runner) -> DestinationBackend:
    if config.type == "local":
        return LocalDestination(config, runner)
    return SshDestination(config, runner)
