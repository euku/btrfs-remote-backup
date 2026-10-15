"""Restore operations (milestone M3).

Three tiers:

1. browse a snapshot and restore individual files or folders;
2. restore a whole subvolume by sending it back from the destination;
3. bare-metal bootstrap (CLI only, see :mod:`btrfs_remote_backup.restore.bootstrap`).

A locally attached destination is read directly.  On an SSH destination the
backup account cannot read the snapshots itself, so single files go through
the receiver: ``LIST`` lists one directory and ``ARCHIVE`` streams one file or
folder as tar, which is unpacked into a private staging folder beside the
target.  Only what was selected crosses the network -- not the whole
snapshot.  Copies into place use ``rsync -aHAX`` so permissions, ACLs, xattrs
and hardlinks survive.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from stat import S_ISDIR, S_ISLNK

from ..config import Config
from ..core.protocol import ProtocolError, normalize_snapshot_path
from ..core.remote import make_destination
from ..core.runner import Runner
from ..core.snapshots import Snapshot
from ..core.space import space_cache_path
from ..errors import BtrfsRemoteBackupError, RemoteError
from ..i18n import Translatable
from ..state import RunRecord, StateStore

log = logging.getLogger(__name__)

# Prefix of the private folder a remote file restore unpacks into.
STAGING_PREFIX = ".btrfs-remote-backup-restore-"


class RestoreError(BtrfsRemoteBackupError):
    """A restore could not be completed."""


@dataclass(frozen=True)
class FileEntry:
    """One entry in a snapshot's directory listing."""

    name: str
    path: str
    is_dir: bool
    size: int
    modified: datetime
    # A symlink is listed as the link itself, never followed (not even to a
    # directory): that is what was backed up and what a restore recreates.
    is_link: bool = False

    @property
    def kind(self) -> str:
        if self.is_link:
            return "link"
        return "dir" if self.is_dir else "file"

    def as_dict(self) -> dict[str, str]:
        return {
            "name": self.name,
            "path": self.path,
            "type": self.kind,
            "size": str(self.size),
            "modified": self.modified.isoformat(),
        }


@dataclass(frozen=True)
class RestoreResult:
    destination: Path
    restored: tuple[str, ...]

    @property
    def destination_str(self) -> str:
        return str(self.destination)


class RestoreService:
    """Snapshot browsing and restoring."""

    def __init__(self, config: Config, runner: Runner | None = None) -> None:
        self.config = config
        self.runner = runner or Runner()
        self.destination = make_destination(
            config.destination, self.runner, space_cache=space_cache_path(config.state_path)
        )

    # ---- inventory -------------------------------------------------------

    def list_snapshots(self, source: str) -> list[Snapshot]:
        """Snapshots available for restore, newest first."""
        snapshots = self.destination.list_snapshots(source)
        return sorted(snapshots, key=lambda s: s.created, reverse=True)

    def list_runs(self, limit: int = 20) -> list[RunRecord]:
        try:
            with StateStore(self.config.state_path) as state:
                return state.recent_runs(limit=limit)
        except Exception:  # noqa: BLE001 - history is non-essential
            return []

    def snapshot_path(self, source: str, name: str) -> Path:
        """Validate ``name`` and return its path on the destination.

        ``name`` comes from a D-Bus client, so it is checked against the known
        inventory rather than being trusted as a path component.
        """
        available = {s.name for s in self.destination.list_snapshots(source)}
        if name not in available:
            raise RestoreError(
                Translatable(
                    "no snapshot {name} for source {source}", name=repr(name), source=repr(source)
                )
            )
        return self.destination.source_dir(source) / name

    @property
    def is_remote(self) -> bool:
        return self.destination.config.is_remote

    # ---- browsing --------------------------------------------------------

    def browse(self, source: str, name: str, subpath: str = "") -> list[FileEntry]:
        """List one directory inside a snapshot."""
        snapshot = self.snapshot_path(source, name)
        if self.is_remote:
            return self._browse_remote(source, name, subpath)
        root = snapshot
        target = _safe_join(root, subpath)
        if not target.is_dir():
            raise RestoreError(
                Translatable("not a directory inside the snapshot: {path}", path=subpath)
            )
        entries: list[FileEntry] = []
        for child in target.iterdir():
            try:
                stat = child.lstat()
            except OSError:
                continue
            relative = child.relative_to(root)
            entries.append(
                FileEntry(
                    name=child.name,
                    path=str(relative),
                    is_dir=S_ISDIR(stat.st_mode),
                    size=stat.st_size,
                    modified=datetime.fromtimestamp(stat.st_mtime),
                    is_link=S_ISLNK(stat.st_mode),
                )
            )
        return _sorted_entries(entries)

    def _browse_remote(self, source: str, name: str, subpath: str) -> list[FileEntry]:
        relative = _relative(subpath)
        try:
            listed = self.destination.list_directory(source, name, relative)
        except RemoteError as exc:
            raise RestoreError(
                Translatable(
                    "cannot list {path} in snapshot {name}: {detail}",
                    path=subpath or "/",
                    name=name,
                    detail=str(exc),
                )
            ) from exc
        return _sorted_entries(
            [
                FileEntry(
                    name=entry.name,
                    path=f"{relative}/{entry.name}" if relative else entry.name,
                    is_dir=entry.is_dir,
                    size=entry.size,
                    modified=datetime.fromtimestamp(entry.mtime),
                    is_link=entry.kind == "l",
                )
                for entry in listed
            ]
        )

    # ---- restoring -------------------------------------------------------

    def restore_paths(
        self,
        source: str,
        name: str,
        paths: list[str],
        target: Path | str | None = None,
        *,
        overwrite: bool = False,
        home: Path | None = None,
        owner: tuple[int, int] | None = None,
    ) -> RestoreResult:
        """Copy selected paths out of a snapshot.

        By default files land in a timestamped folder rather than overwriting
        the originals, which is the safe choice and mirrors what users expect
        from Time Machine's "restore to a new location".  That folder is
        created in ``home`` (default: this process's home); the daemon passes
        the caller's home and ``owner`` (uid, gid), so the user owns the
        folder created for them rather than root.
        """
        if not paths:
            raise RestoreError(Translatable("no paths selected for restore"))
        snapshot = self.snapshot_path(source, name)
        destination = Path(target) if target else self._default_target(name, home)
        if not overwrite:
            created = not destination.exists()
            destination.mkdir(parents=True, exist_ok=True)
            if created and owner is not None:
                os.chown(destination, *owner)

        if self.is_remote:
            restored = self._restore_remote(source, name, paths, destination, overwrite)
            return RestoreResult(destination=destination, restored=tuple(restored))

        restored: list[str] = []
        root = snapshot
        for relative in paths:
            origin = _safe_join(root, relative)
            if not origin.exists():
                raise RestoreError(
                    Translatable(
                        "{path} does not exist in snapshot {name}", path=relative, name=name
                    )
                )
            out = destination if overwrite else destination / Path(relative).name
            self._copy(origin, out, overwrite=overwrite)
            restored.append(relative)
        return RestoreResult(destination=destination, restored=tuple(restored))

    def _restore_remote(
        self, source: str, name: str, paths: list[str], destination: Path, overwrite: bool
    ) -> list[str]:
        """Fetch each selected path with ARCHIVE and put it in place.

        Every path is unpacked into its own staging folder (two selections
        may share a name), which sits beside the target so that putting the
        result in place is a rename on the same filesystem.  The staging
        folder is private (0700) and removed afterwards, also on failure.
        """
        relatives = [_relative(path) for path in paths]
        if any(not relative for relative in relatives):
            raise RestoreError(
                Translatable(
                    "select files or folders inside the snapshot; to get the whole "
                    "snapshot back, restore the subvolume instead"
                )
            )
        staging_parent = destination if not overwrite else destination.parent
        staging = Path(tempfile.mkdtemp(prefix=STAGING_PREFIX, dir=staging_parent))
        restored: list[str] = []
        try:
            for index, (path, relative) in enumerate(zip(paths, relatives, strict=True)):
                into = staging / str(index)
                into.mkdir()
                origin = self._fetch_remote(source, name, relative, into)
                out = destination if overwrite else destination / origin.name
                self._place(origin, out, overwrite=overwrite)
                restored.append(path)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        return restored

    def _fetch_remote(self, source: str, name: str, relative: str, into: Path) -> Path:
        from ..core.transfer import run_pipeline

        try:
            fetch = self.destination.archive_argv(source, name, relative)
        except RemoteError as exc:
            raise RestoreError(
                Translatable(
                    "cannot restore {path} from snapshot {name}: {detail}",
                    path=relative,
                    name=name,
                    detail=str(exc),
                )
            ) from exc
        # The archive comes from the backup host, so it is unpacked into an
        # empty private folder, never over live data.  GNU tar refuses
        # absolute and ".." member names and does not write through symlinks
        # it has just extracted.  As root it keeps owners and modes; numeric
        # ids, because the snapshot came from this machine.
        extract = [
            "tar",
            "--extract",
            "--file=-",
            f"--directory={into}",
            "--numeric-owner",
            "--acls",
            "--xattrs",
            "--xattrs-include=*",
        ]
        log.info("fetching %s from %s/%s", relative, source, name)
        result = run_pipeline([fetch, extract], self.runner)
        if not result.ok:
            detail = result.send_stderr if result.send_returncode else result.receive_stderr
            raise RestoreError(
                Translatable(
                    "cannot restore {path} from snapshot {name}: {detail}",
                    path=relative,
                    name=name,
                    detail=_last_line(detail) or "transfer failed",
                )
            )
        origin = into / PurePosixPath(relative).name
        if not origin.exists() and not origin.is_symlink():
            raise RestoreError(
                Translatable("{path} does not exist in snapshot {name}", path=relative, name=name)
            )
        return origin

    def _place(self, origin: Path, target: Path, *, overwrite: bool) -> None:
        """Move a staged item into place; copy where moving cannot be done."""
        if not overwrite and not target.exists() and not target.is_symlink():
            try:
                os.rename(origin, target)
                return
            except OSError:
                log.debug("could not move %s into place; copying", origin)
        self._copy(origin, target, overwrite=overwrite)

    def _default_target(self, name: str, home: Path | None = None) -> Path:
        return (home or Path.home()) / f"Restored {name}"

    def _copy(self, origin: Path, target: Path, *, overwrite: bool) -> None:
        # A symlink is copied as a link, never followed: a staged one may
        # point anywhere on this machine.
        is_dir = origin.is_dir() and not origin.is_symlink()
        if shutil.which("rsync"):
            source_arg = f"{origin}/" if is_dir else str(origin)
            # --sparse: btrfs send/receive keeps holes, so must the copy, or a
            # sparse disk image is written out in full.
            argv = ["rsync", "-aHAX", "--sparse", "--info=progress2"]
            if not overwrite:
                argv.append("--ignore-existing")
            argv += [source_arg, str(target)]
            self.runner.run(argv)
            return
        # Fallback keeps mode/times but not ACLs/xattrs.  Like rsync
        # --ignore-existing, it never replaces a file without ``overwrite``.
        log.warning("rsync not found; falling back to a plain copy")

        def copy_file(src: str, dst: str) -> str:
            if not overwrite and os.path.lexists(dst):
                return dst
            return shutil.copy2(src, dst, follow_symlinks=False)

        if is_dir:
            shutil.copytree(
                origin, target, dirs_exist_ok=True, symlinks=True, copy_function=copy_file
            )
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            copy_file(str(origin), str(target))

    def restore_subvolume(self, source: str, name: str) -> Path:
        """Send a whole snapshot back from the destination.

        The result is a new local subvolume next to the snapshot directory; it
        is never swapped in automatically -- the caller decides when to make it
        the live one, which for ``/`` means a reboot.
        """
        snapshot = self.snapshot_path(source, name)
        target_dir = self.config.snapshot_base / source
        target_dir.mkdir(parents=True, exist_ok=True)
        received = target_dir / f"{name}-restored"
        if received.exists():
            raise RestoreError(
                Translatable("restore target already exists: {path}", path=received)
            )
        # btrfs receive names the subvolume after the snapshot, and the local
        # snapshot of that name usually still exists (it is the next send
        # parent).  Receive into a private staging directory instead.
        staging = Path(tempfile.mkdtemp(prefix=f".restore-{name}-", dir=target_dir))
        produced = staging / name

        send_argv = self._remote_send_argv(snapshot)
        receive_argv = ["btrfs", "receive", str(staging)]
        from ..core.transfer import run_pipeline

        log.info("restoring %s/%s into %s", source, name, target_dir)
        try:
            result = run_pipeline([send_argv, receive_argv], self.runner)
            if not result.ok:
                raise RestoreError(
                    Translatable(
                        "restore failed: send={send} receive={receive} {detail}",
                        send=result.send_returncode,
                        receive=result.receive_returncode,
                        detail=result.receive_stderr,
                    )
                )
            # A read-only subvolume cannot move to another directory (its ".."
            # would change), so publish a read-only snapshot of it instead.
            self.runner.run(
                ["btrfs", "subvolume", "snapshot", "-r", str(produced), str(received)]
            )
        finally:
            if produced.exists():
                self.runner.run(["btrfs", "subvolume", "delete", str(produced)], check=False)
            try:
                staging.rmdir()
            except OSError:
                log.warning("could not remove the restore staging directory %s", staging)
        return received

    def _remote_send_argv(self, snapshot: Path) -> list[str]:
        """Argv that emits a verified snapshot's send stream on stdout."""
        source, name = self._snapshot_identity(snapshot)
        return self.destination.send_argv(source, name)

    def _snapshot_identity(self, snapshot: Path) -> tuple[str, str]:
        try:
            relative = snapshot.relative_to(self.destination.root)
        except ValueError as exc:
            raise RestoreError(
                Translatable("snapshot path is outside destination: {path}", path=snapshot)
            ) from exc
        if len(relative.parts) != 2:
            raise RestoreError(Translatable("invalid snapshot path: {path}", path=snapshot))
        return relative.parts[0], relative.parts[1]

    # ---- diagnostics -----------------------------------------------------

    def check(self) -> None:
        try:
            self.destination.check_reachable()
        except RemoteError as exc:
            raise RestoreError(str(exc)) from exc


def _sorted_entries(entries: list[FileEntry]) -> list[FileEntry]:
    return sorted(entries, key=lambda e: (not e.is_dir, e.name.lower()))


def _relative(subpath: str) -> str:
    """A D-Bus supplied path, normalized for the receiver ("" = the root)."""
    try:
        return normalize_snapshot_path(subpath)
    except ProtocolError as exc:
        raise RestoreError(
            Translatable("path escapes the snapshot: {path}", path=subpath)
        ) from exc


def _last_line(text: str) -> str:
    lines = [line for line in (text or "").splitlines() if line.strip()]
    return lines[-1].strip() if lines else ""


def _safe_join(root: Path, relative: str) -> Path:
    """Join ``relative`` under ``root``, refusing to escape it.

    Restore paths arrive over D-Bus, so ``../..`` must not be able to reach the
    rest of the filesystem.
    """
    candidate = (root / relative.lstrip("/")).resolve()
    root_resolved = root.resolve()
    if candidate != root_resolved and root_resolved not in candidate.parents:
        raise RestoreError(Translatable("path escapes the snapshot: {path}", path=relative))
    return candidate


def check_subprocess(argv: list[str]) -> bool:  # pragma: no cover - helper
    try:
        subprocess.run(argv, check=True, capture_output=True)  # noqa: S603
        return True
    except (OSError, subprocess.CalledProcessError):
        return False
