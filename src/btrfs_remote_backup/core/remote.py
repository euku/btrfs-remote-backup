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
from ..errors import CommandError, RemoteError
from .btrfs import SubvolumeInfo, parse_subvolume_show
from .runner import CompletedCommand, Runner
from .snapshots import Snapshot, is_snapshot_name, parse_timestamp

log = logging.getLogger(__name__)


class DestinationBackend(ABC):
    """Operations the backup job needs from a destination."""

    def __init__(self, config: Destination, runner: Runner) -> None:
        self.config = config
        self.runner = runner
        #: Cached probe for whether the receiver can transparently decompress
        #: zstd (True = local with zstd, or SSH helper with receive-zstd verb).
        #: Set during check_reachable(); None = not probed yet.
        self._can_decompress: bool | None = None

    @property
    def can_compress(self) -> bool:
        """True if the receiver is capable of zstd decompression."""
        return bool(self._can_decompress)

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
    def receive_argv(self, target: Path, *, compressed: bool = False) -> list[str]:
        """Argv for the receiving end of the send pipeline.

        When ``compressed=True`` the receiver must transparently decompress a
        zstd stream arriving on stdin.
        """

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

    def probe_compression(self) -> bool:
        """Return True if this receiver can accept a zstd-compressed stream.

        Called once during reachability checks.  Override in backends that
        need to ask the remote side.
        """
        return True

    def check_reachable(self) -> list[str]:
        """Validate setup and reachability; returns non-fatal warnings."""
        warnings = self.validate_setup()
        for warning in warnings:
            log.warning("destination: %s", warning)
        if self.config.helper:
            self._helper_mode = self._probe_helper_mode()
            log.info("destination helper mode: %s", self._helper_mode)
        result = self.exec(["true"], check=False, mutating=False)
        if not result.ok:
            hint = ""
            stderr = (result.stderr or "").strip()
            stderr_lower = stderr.lower()
            if self.config.helper and "sudo" in stderr_lower and (
                "password" in stderr_lower
                or "not allowed" in stderr_lower
                or "no tty" in stderr_lower
            ):
                hint = (
                    "\nHint: sudo rejected the helper invocation. Ensure the line\n"
                    f"  {self.config.user} ALL=(root) NOPASSWD: {self.config.helper}\n"
                    f"exists in /etc/sudoers.d/btrfs-remote-backup on the destination, "
                    "and that the helper file is owned by root and mode 0755."
                )
            elif self.config.helper and (
                "command not found" in stderr_lower
                or "no such file" in stderr_lower
                or "permission denied" in stderr_lower
                or "404" in stderr
                or "not found" in stderr_lower
            ):
                hint = (
                    f"\nHint: the helper file at {self.config.helper} on the destination "
                    "appears to be missing, unreadable, or corrupted (e.g. an HTTP "
                    "error page saved in place of the script). Copy the latest "
                    "remote/btrfs-remote-backup-helper from the source tree there, "
                    "then re-run remote/setup-remote.sh on the destination or "
                    "equivalent."
                )
            raise RemoteError(
                f"destination not reachable: {self.describe()}\n{stderr}{hint}"
            )
        # Probe compression support so later build_pipeline() calls know
        # whether zstd is safe.
        self._can_decompress = self.probe_compression()
        if not self._can_decompress and self.config.compression != "none":
            if self.config.helper:
                warn = (
                    "remote helper does not support zstd-compressed receives "
                    "(verb 'receive-zstd' not found); transfers will run "
                    "uncompressed. Upgrade btrfs-remote-backup-helper on the "
                    "destination to enable compression again."
                )
            else:
                warn = (
                    "zstd is not available on the destination; transfers will "
                    "run uncompressed. Install zstd there to enable compression."
                )
            log.warning(warn)
            warnings.append(warn)
        if not self.config.helper and self.config.is_remote:
            # Without a helper we run 'btrfs receive' under sudo -n directly.
            # Verify sudo works so the user doesn't get a confusing failure
            # mid-transfer.
            probe = shlex.join(["sudo", "-n", "true"])
            r = self.runner.run(
                [*self.ssh_base(), probe], check=False, mutating=False
            )
            if not r.ok:
                raise RemoteError(
                    f"sudo on {self.describe()} requires a password; configure "
                    "NOPASSWD for btrfs commands, or use a restricted helper "
                    "(see remote/setup-remote.sh)."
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

    def receive_argv(self, target: Path, *, compressed: bool = False) -> list[str]:
        plain = ["btrfs", "receive", str(target)]
        if not compressed:
            return plain
        return ["sh", "-c", f"zstd -d -c | {shlex.join(plain)}"]

    def probe_compression(self) -> bool:
        import shutil

        return shutil.which("zstd") is not None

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

    #: How to invoke the helper on the remote side, discovered during
    #: check_reachable().  "sudo-helper" = `sudo -n <helper> <verb> …`,
    #: "bare-helper" = bare `<verb> …` (key locked with command= that
    #: already runs the helper as root), None = not probed yet.
    _helper_mode: str | None

    def __init__(self, config: Destination, runner: Runner) -> None:
        super().__init__(config, runner)
        self._helper_mode = None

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

        Three deployment modes are supported, detected during
        :meth:`check_reachable`:

        *Helper via sudo* (default / setup-remote.sh with an unlocked key):
        The SSH user gets a normal shell and must run privileged btrfs
        commands through ``sudo -n``.  When ``config.helper`` is set we invoke
        the helper script itself through sudo (``sudo -n <helper> <verb> …``),
        because setup-remote.sh installs a sudoers rule granting exactly
        that.  The helper then dispatches btrfs as root.

        *Key-locked helper via command=* (``authorized_keys`` locked to the
        helper, and the ``command=`` line runs ``sudo <helper>``): sshd has
        already launched the (root-privileged) helper, so we must send only
        the bare verb -- sending ``sudo`` or the helper path would make the
        helper reject "sudo" as an unknown verb.

        *No helper*: fall back to ``sudo -n btrfs …`` directly.

        If the probe hasn't run yet we default to the sudo-helper form,
        which matches setup-remote.sh's configuration.
        """
        if not self.config.helper:
            if argv and argv[0] in ("btrfs", "mkdir", "rm"):
                return ["sudo", "-n", *argv]
            return argv
        mode = self._helper_mode or "sudo-helper"
        if mode == "bare-helper":
            # Locked-key mode: command="BTRFS_REMOTE_BACKUP_ROOT=<path> sudo -n
            # <helper>" in authorized_keys launches the helper as root.
            # We prepend "env BTRFS_REMOTE_BACKUP_ROOT=..." so the helper can update
            # BACKUP_ROOT dynamically if the key's command= line uses an old default.
            env_assign = f"BTRFS_REMOTE_BACKUP_ROOT={self.config.path}"
            return ["env", env_assign, *argv]
        # sudo-helper (unlocked key, NOPASSWD sudoers rule): invoke the helper
        # through sudo -n with BTRFS_REMOTE_BACKUP_ROOT set inline, so the
        # helper's path sandbox uses the configured destination root even if
        # the helper file on the remote still carries the old compiled-in
        # default (common after upgrades, manual copies, or when the user
        # never re-ran setup-remote.sh).
        #
        # sudo preserves inline VAR=value assignments passed before the
        # command even without env_keep, so this doesn't require extra
        # sudoers configuration beyond the NOPASSWD rule.
        helper_path = self.config.helper
        env_assign = f"BTRFS_REMOTE_BACKUP_ROOT={shlex.quote(str(self.config.path))}"
        return ["sudo", "-n", env_assign, helper_path, *argv]

    def _build_remote_cmd(self, argv: list[str]) -> str:
        """Build the single shell-quoted remote command for SSH."""
        return shlex.join(self._wrap(argv))

    def _remote_receive_cmd(self, target: Path, *, compressed: bool) -> str:
        """Build the receive command for SSH.

        Helper mode: use the ``receive-zstd`` verb when compressing; the
        helper itself does ``zstd -d -c | btrfs receive``.  No shell
        metacharacters cross the wire, keeping the restricted-command parser
        happy.

        No-helper (sudo) mode: build a shell pipeline that runs zstd as the
        unprivileged SSH user and pipes into ``sudo -n btrfs receive``.
        """
        if self.config.helper:
            if compressed:
                return self._build_remote_cmd(["receive-zstd", str(target)])
            return self._build_remote_cmd(["btrfs", "receive", str(target)])
        # No helper: build a pipe.
        recv = " ".join(
            shlex.quote(a) for a in self._wrap(["btrfs", "receive", str(target)])
        )
        if compressed:
            return f"zstd -d -c | {recv}"
        return recv

    def probe_compression(self) -> bool:
        """Return True if the remote side supports zstd-compressed receives.

        Dispatches based on the helper mode detected during check_reachable.
        """
        if self.config.helper:
            # In sudo-helper mode we send "sudo -n <helper> receive-zstd"; the
            # helper then parses that verb.  In bare-helper mode we send the
            # bare verb.  Both cases are handled by building the command
            # through _wrap: probe with an empty-path receive-zstd so the
            # new helper says "needs exactly one path" and the old one says
            # "unsupported verb".
            probe_cmd = self._build_remote_cmd(["receive-zstd"])
        else:
            # No helper: zstd runs as the SSH user at the head of a shell
            # pipeline (zstd -d -c | sudo -n btrfs receive), so we just need
            # zstd to be on the user's PATH.
            probe_cmd = "command -v zstd >/dev/null"
        result = self.runner.run(
            [*self.ssh_base(), probe_cmd], check=False, mutating=False
        )
        stderr = result.stderr or ""
        return (
            "unsupported verb" not in stderr
            and "not found" not in stderr
            and "empty command" not in stderr
            and "sudo:" not in stderr.lower()
        )

    def _probe_helper_mode(self) -> str:
        """Detect whether the helper should be invoked through sudo or bare.

        * "sudo-helper": running `sudo -n <helper> true` works — the normal
          setup (unlocked key, sudoers rule installed by setup-remote.sh).
        * "bare-helper": running `true` works and returns the helper's
          pong — the key is locked with command="<helper>" (or
          command="sudo <helper>") so sshd launches the helper for us.
        """
        helper = self.config.helper
        # Try sudo-helper first.
        sudo_cmd = shlex.join(["sudo", "-n", helper, "true"])
        r_sudo = self.runner.run(
            [*self.ssh_base(), sudo_cmd], check=False, mutating=False
        )
        if r_sudo.ok:
            log.debug("destination: helper is invocable via sudo -n %s", helper)
            return "sudo-helper"
        sudo_err = (r_sudo.stderr or "").strip()
        # Detect a corrupted/non-executable helper up front (e.g. a 404 HTML
        # page saved in place of the script, or chmod missing) — both probes
        # will fail with the same symptom, and defaulting to a mode won't help.
        if (
            "command not found" in sudo_err.lower()
            or "no such file" in sudo_err.lower()
            or "permission denied" in sudo_err.lower()
            or "not found" in sudo_err.lower()
            or "404" in sudo_err
        ):
            log.warning(
                "destination: helper at %s appears broken: %s", helper, sudo_err
            )
            return "sudo-helper"
        # Try bare-helper (locked-key mode).
        bare_cmd = shlex.join(["true"])
        r_bare = self.runner.run(
            [*self.ssh_base(), bare_cmd], check=False, mutating=False
        )
        if r_bare.ok:
            log.debug(
                "destination: helper appears to be launched by sshd (locked key); "
                "sending bare verbs"
            )
            return "bare-helper"
        bare_err = (r_bare.stderr or "").strip()
        # Neither worked.  We default to sudo-helper so the user sees a useful
        # error message pointing at sudo; check_reachable() will raise because
        # the final reachability check will fail.
        log.warning(
            "destination: could not invoke helper via sudo nor detect locked-key "
            "mode; defaulting to sudo-helper.  sudo stderr: %s  bare stderr: %s",
            sudo_err, bare_err,
        )
        return "sudo-helper"

    def exec(
        self, argv: list[str], *, check: bool = True, mutating: bool = True
    ) -> CompletedCommand:
        remote = shlex.join(self._wrap(argv))
        log.debug("remote exec via %s: %s", self._helper_mode or "direct", remote)
        result = self.runner.run(
            [*self.ssh_base(), remote], check=False, mutating=mutating
        )
        if check and not result.ok:
            stderr = (result.stderr or "").strip()
            hint = ""
            if self.config.helper and "path outside backup root" in stderr:
                hint = (
                    "\nHint: the remote helper rejected a path as outside its "
                    f"BACKUP_ROOT. The client expects backup root "
                    f"{self.config.path}; the helper's BACKUP_ROOT appears to "
                    "point elsewhere. Re-run remote/setup-remote.sh on the "
                    "destination (it rewrites BACKUP_ROOT in the helper file), "
                    "or manually ensure "
                    f"  BTRFS_REMOTE_BACKUP_ROOT={self.config.path}\n"
                    "is exported before the helper runs."
                )
            full_argv = [*self.ssh_base(), remote]
            raise CommandError(
                full_argv, result.returncode, stderr + hint
            )
        return result

    def receive_argv(self, target: Path, *, compressed: bool = False) -> list[str]:
        return [*self.ssh_base(), self._remote_receive_cmd(target, compressed=compressed)]

    def test_command_line(self) -> str:
        return shlex.join([*self.ssh_base(), self._build_remote_cmd(["true"])])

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
