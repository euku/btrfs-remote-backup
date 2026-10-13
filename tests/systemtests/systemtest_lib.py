"""Helpers shared by the system tests.

Everything here talks to the real kernel, btrfs-progs and OpenSSH.  It is only
ever imported inside the disposable test VM: ``conftest.py`` refuses to run
anywhere else before any test module is collected.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import subprocess
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

#: Fixture filesystems are mounted below here: the daemon unit's
#: ReadWritePaths include /mnt, and pytest's tmp_path is invisible to the
#: daemon (PrivateTmp) and would sit on a tmpfs in RAM.
MOUNT_BASE = Path("/mnt/brb-systemtest")

#: Commands that must exist in the VM.  build_pipeline silently drops pv and
#: zstd when they are missing, which would make the rollback and compression
#: tests prove nothing, so their absence is an error, not a skip.
REQUIRED_TOOLS = (
    "btrfs", "mkfs.btrfs", "losetup", "mount", "umount", "pv", "zstd",
    "ssh", "sshd", "sshfs", "rsync", "setfacl", "getfacl", "setfattr", "getfattr",
    "systemctl", "busctl", "journalctl",
)


def run(
    argv: Iterable[Any],
    *,
    check: bool = True,
    input: str | bytes | None = None,
    timeout: float | None = 300,
    env: dict[str, str] | None = None,
    text: bool = True,
) -> subprocess.CompletedProcess:
    """Run a command without a shell and return its completed process."""
    argv = [str(arg) for arg in argv]
    result = subprocess.run(
        argv,
        input=input,
        capture_output=True,
        text=text,
        timeout=timeout,
        env=env,
        check=False,
    )
    if check and result.returncode != 0:
        raise AssertionError(
            f"command failed ({result.returncode}): {' '.join(argv)}\n"
            f"stdout: {result.stdout}\nstderr: {result.stderr}"
        )
    return result


# ---- btrfs -------------------------------------------------------------------


@dataclass
class BtrfsFs:
    """A loopback Btrfs filesystem created for one test."""

    mountpoint: Path
    device: str
    image: Path

    def __truediv__(self, other: str) -> Path:
        return self.mountpoint / other


class BtrfsFactory:
    """Creates loopback Btrfs filesystems and destroys exactly those."""

    def __init__(self, image_dir: Path, label: str) -> None:
        self.image_dir = image_dir
        self.label = re.sub(r"[^A-Za-z0-9_.-]", "_", label)[:60]
        self.created: list[BtrfsFs] = []

    def __call__(self, name: str, size: str = "2G") -> BtrfsFs:
        image = self.image_dir / f"{name}.img"
        mountpoint = MOUNT_BASE / f"{self.label}-{name}"
        run(["truncate", "-s", size, image])  # sparse: costs only what is written
        run(["mkfs.btrfs", "-q", "-f", image])
        device = run(["losetup", "--find", "--show", image]).stdout.strip()
        fs = BtrfsFs(mountpoint=mountpoint, device=device, image=image)
        self.created.append(fs)
        mountpoint.mkdir(parents=True, exist_ok=True)
        run(["mount", device, mountpoint])
        return fs

    def cleanup(self) -> None:
        for fs in reversed(self.created):
            try:
                # Plain umount first; a lazy one only when a failing test left
                # a handle open, so one failure does not cascade.
                if run(["umount", fs.mountpoint], check=False).returncode != 0:
                    run(["umount", "-l", fs.mountpoint], check=False)
            finally:
                # Only our own device: never `losetup -D`.
                run(["losetup", "-d", fs.device], check=False)
                try:
                    fs.mountpoint.rmdir()
                except OSError:
                    pass
        self.created.clear()


_FIELD = re.compile(r"^\s*([A-Za-z ]+?):\s*(.*?)\s*$")


def subvolume_show(path: Path) -> dict[str, str]:
    """Fields of ``btrfs subvolume show``, keys lower-cased.

    Parsed independently of the product's parser on purpose: a system test
    must not share the code it checks.
    """
    output = run(["btrfs", "subvolume", "show", path]).stdout
    fields: dict[str, str] = {}
    for line in output.splitlines()[1:]:
        match = _FIELD.match(line)
        if match:
            fields.setdefault(match.group(1).strip().lower(), match.group(2))
    return fields


def uuid_of(path: Path) -> str:
    return subvolume_show(path)["uuid"]


def received_uuid_of(path: Path) -> str | None:
    value = subvolume_show(path).get("received uuid", "-")
    return None if value in ("", "-") else value


def is_subvolume(path: Path) -> bool:
    return run(["btrfs", "subvolume", "show", path], check=False).returncode == 0


def is_readonly(path: Path) -> bool:
    return run(["btrfs", "property", "get", "-ts", path, "ro"]).stdout.strip() == "ro=true"


def subvolume_paths(fs: BtrfsFs) -> set[str]:
    """Paths (relative to the filesystem) of every subvolume on ``fs``."""
    run(["btrfs", "subvolume", "sync", fs.mountpoint], timeout=600)
    output = run(["btrfs", "subvolume", "list", fs.mountpoint]).stdout
    return {line.split(" path ", 1)[1] for line in output.splitlines() if " path " in line}


def create_subvolume(path: Path) -> Path:
    run(["btrfs", "subvolume", "create", path])
    return path


# ---- file trees ------------------------------------------------------------


def write_random(path: Path, size: int) -> None:
    """Write ``size`` bytes that do not compress (so stream sizes are honest)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        remaining = size
        while remaining > 0:
            chunk = min(remaining, 1 << 20)
            handle.write(os.urandom(chunk))
            remaining -= chunk
        handle.flush()
        os.fsync(handle.fileno())


def populate(root: Path) -> None:
    """A small tree with the kinds of entries a backup must carry."""
    (root / "docs").mkdir(parents=True, exist_ok=True)
    (root / "docs" / "readme.txt").write_text("hello btrfs\n")
    (root / "docs" / "empty").write_bytes(b"")
    write_random(root / "data" / "blob.bin", 3 * 1024 * 1024)
    (root / "link").symlink_to("docs/readme.txt")
    os.link(root / "docs" / "readme.txt", root / "docs" / "hardlink.txt")
    (root / "private").mkdir()
    (root / "private" / "secret").write_text("0600\n")
    os.chmod(root / "private" / "secret", 0o600)
    os.chmod(root / "private", 0o700)
    os.chown(root / "private" / "secret", 1234, 2345)


def tree_digest(root: Path) -> dict[str, tuple]:
    """Content, type, mode and ownership of every entry below ``root``."""
    digest: dict[str, tuple] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(dirnames + filenames):
            path = Path(dirpath) / name
            rel = str(path.relative_to(root))
            st = path.lstat()
            if stat.S_ISLNK(st.st_mode):
                content: str = "link:" + os.readlink(path)
            elif stat.S_ISREG(st.st_mode):
                content = hashlib.sha256(path.read_bytes()).hexdigest()
            else:
                content = ""
            digest[rel] = (stat.S_IFMT(st.st_mode), stat.S_IMODE(st.st_mode),
                           st.st_uid, st.st_gid, content)
    return digest


# ---- time ------------------------------------------------------------------


class FakeClock:
    """Injected into the job manager so runs get distinct, controlled names."""

    def __init__(self, start: datetime | None = None) -> None:
        self.now = (start or datetime(2026, 1, 5, 12, 0, 0))

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> datetime:
        self.now += timedelta(**delta)
        return self.now


def wait_for(
    predicate: Callable[[], Any], *, timeout: float = 60, interval: float = 0.2, what: str = ""
) -> Any:
    """Poll ``predicate`` until it returns something truthy."""
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out after {timeout}s waiting for {what or predicate}")
        time.sleep(interval)


# ---- processes -------------------------------------------------------------


def find_processes(*argv_prefix: str) -> list[int]:
    """PIDs whose command line starts with ``argv_prefix``."""
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        argv = [part.decode(errors="replace") for part in raw.split(b"\0") if part]
        if argv and _matches(argv, argv_prefix):
            found.append(int(entry.name))
    return found


def _matches(argv: list[str], prefix: tuple[str, ...]) -> bool:
    if len(argv) < len(prefix):
        return False
    first = os.path.basename(argv[0])
    return first == prefix[0] and argv[1:len(prefix)] == list(prefix[1:])


# ---- product configuration ---------------------------------------------------


def deep_merge(base: dict, overrides: dict) -> dict:
    merged = dict(base)
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


class BackupEnv:
    """A source filesystem with one live subvolume, backed up to ``dest_root``.

    ``destination`` holds the ``[destination]`` table (a local one by
    default).  Product paths are pointed into the fixtures through the
    configuration, never by patching code (SYSTEM-TESTS.md §4).
    """

    def __init__(
        self,
        src: BtrfsFs,
        dest_root: Path,
        state_dir: Path,
        *,
        name: str = "live",
        destination: dict | None = None,
        dest_fs: BtrfsFs | None = None,
        clock: FakeClock | None = None,
    ) -> None:
        self.src = src
        self.dest = dest_fs
        self.name = name
        self.live = create_subvolume(src / name)
        populate(self.live)
        self.snapshot_base = src / ".snapshots"
        self.dest_root = dest_root
        self.dest_root.mkdir(parents=True, exist_ok=True)
        self.state_dir = state_dir
        self.clock = clock or FakeClock()
        self.destination = destination or {
            "type": "local",
            "local_path": str(self.dest_root),
            "compression": "none",
        }

    def config_dict(self, **overrides: Any) -> dict:
        base = {
            "version": 2,
            "language": "en",
            "paths": {
                "snapshot_base": str(self.snapshot_base),
                "state": str(self.state_dir / "state.db"),
                "lock": str(self.state_dir / "run.lock"),
            },
            "schedule": {"mode": "manual", "on_ac_only": False, "skip_if_metered": False},
            "source": [{"subvolume": str(self.live), "name": self.name}],
            "destination": dict(self.destination),
            "retention": {
                "remote": {
                    "keep_all_hours": 1000, "keep_hourly": 0, "keep_daily": 0,
                    "keep_weekly": 0, "keep_monthly": 0, "keep_yearly": 0,
                },
                "local": {"keep_snapshots": 2},
            },
            "behaviour": {"allow_full_send": "always", "notify": "never"},
        }
        return deep_merge(base, overrides)

    def config(self, **overrides: Any):
        from btrfs_remote_backup.config import parse_config

        return parse_config(self.config_dict(**overrides))

    def manager(self, **overrides: Any):
        from btrfs_remote_backup.daemon.manager import JobManager

        return JobManager(self.config(**overrides), clock=self.clock)

    def backup(self, *, advance_hours: float = 1, force_full: bool = False, **overrides: Any):
        """One run of the real job manager; returns the single JobResult."""
        self.clock.advance(hours=advance_hours)
        results = self.manager(**overrides).run_sync(force_full=force_full)
        assert len(results) == 1, results
        return results[0]

    @property
    def local_dir(self) -> Path:
        return self.snapshot_base / self.name

    @property
    def dest_dir(self) -> Path:
        return self.dest_root / self.name

    def local_names(self) -> list[str]:
        if not self.local_dir.is_dir():
            return []
        return sorted(p.name for p in self.local_dir.iterdir())

    def dest_names(self) -> list[str]:
        if not self.dest_dir.is_dir():
            return []
        return sorted(p.name for p in self.dest_dir.iterdir() if p.name != "incoming")

    def incoming(self) -> list[str]:
        incoming = self.dest_dir / "incoming"
        return sorted(p.name for p in incoming.iterdir()) if incoming.is_dir() else []

    def runs(self) -> list:
        from btrfs_remote_backup.state import StateStore

        with StateStore(self.state_dir / "state.db") as state:
            return list(reversed(state.recent_runs(limit=100)))
