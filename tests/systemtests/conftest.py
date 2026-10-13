"""System-test guard and fixtures (see tests/SYSTEM-TESTS.md).

These tests run as root against real loop devices, mounts, sshd, systemd and
polkit.  They must never touch the machine of the person running them, so this
module refuses to run anywhere but the disposable VM booted by
``tests/systemtests/run-vm.sh`` -- before a single test module is imported.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
MARKER = Path("/etc/btrfs-remote-backup-systemtest")
CMDLINE_FLAG = "brb.systemtest=1"
REFUSED = 4

HINT = (
    "System tests modify the machine they run on (loop devices, mounts, users, "
    "sshd, systemd units).\nThey only run inside the disposable VM: "
    "use tests/systemtests/run-vm.sh"
)


def guard_problems(
    marker: Path = MARKER,
    cmdline: Path = Path("/proc/cmdline"),
) -> list[str]:
    """Why this is not the system-test VM; empty when it is."""
    problems = []
    if not marker.exists():
        problems.append(f"{marker} does not exist (only the test image has it)")
    try:
        flags = cmdline.read_text().split()
    except OSError:
        flags = []
    if CMDLINE_FLAG not in flags:
        problems.append(f"the kernel command line lacks {CMDLINE_FLAG} (only run-vm.sh sets it)")
    try:
        virt = subprocess.run(
            ["systemd-detect-virt", "--vm"], capture_output=True, text=True, check=False
        )
        is_vm = virt.returncode == 0
    except OSError:
        is_vm = False
    if not is_vm:
        problems.append("systemd-detect-virt --vm does not report a virtual machine")
    if os.geteuid() != 0:
        problems.append("not running as root (the VM's test runner is)")
    return problems


def pytest_configure(config: pytest.Config) -> None:
    # A refusal is a loud error, not a skip: a misconfigured CI job must not
    # pass green with zero tests.
    problems = guard_problems()
    if problems:
        pytest.exit(
            "refusing to run system tests here:\n  - " + "\n  - ".join(problems) + "\n" + HINT,
            returncode=REFUSED,
        )
    sys.path.insert(0, str(HERE))
    _check_environment()


def _check_environment() -> None:
    """Fail loudly when the VM lacks something the tests rely on.

    No modprobe, no package installs and no silent skips: a missing feature
    means the image is wrong.
    """
    from systemtest_lib import REQUIRED_TOOLS

    problems = [f"missing tool: {tool}" for tool in REQUIRED_TOOLS if not shutil.which(tool)]
    filesystems = Path("/proc/filesystems").read_text()
    if "btrfs" not in filesystems.split():
        problems.append("btrfs is not in /proc/filesystems")
    if problems:
        pytest.exit("the test VM is incomplete:\n  - " + "\n  - ".join(problems), returncode=3)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    # Inside the VM pytest runs with `-m systemtest`; an unmarked test would be
    # deselected without a word, so a missing marker is an error.
    unmarked = [item.nodeid for item in items if item.get_closest_marker("systemtest") is None]
    if unmarked:
        raise pytest.UsageError(
            "system tests must carry @pytest.mark.systemtest: " + ", ".join(unmarked)
        )


# ---- fixtures --------------------------------------------------------------


@pytest.fixture
def btrfs_factory(tmp_path: Path, request: pytest.FixtureRequest):
    """Create freshly formatted, mounted loopback Btrfs filesystems.

    ``btrfs_factory("src")`` returns a :class:`BtrfsFs`.  Every filesystem is
    unmounted and its own loop device detached afterwards, even when the test
    fails.  Images are sparse files below ``tmp_path``, on the VM's disk.
    """
    from systemtest_lib import BtrfsFactory

    factory = BtrfsFactory(tmp_path, request.node.name)
    try:
        yield factory
    finally:
        factory.cleanup()


@pytest.fixture
def btrfs_fs(btrfs_factory):
    """One throwaway Btrfs filesystem."""
    return btrfs_factory("fs")


@pytest.fixture
def local_env(btrfs_factory, tmp_path: Path):
    """Source filesystem with a populated live subvolume, plus a local destination."""
    from systemtest_lib import BackupEnv

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    dest = btrfs_factory("dest")
    return BackupEnv(btrfs_factory("src"), dest / "backups", state_dir, dest_fs=dest)


@pytest.fixture(scope="session")
def deployed_remote(tmp_path_factory):
    """The receiver, provisioned once per session by the product's remote setup.

    ``run_remote_setup`` works exactly as for the CLI and the wizard: through
    an administrator SSH account it uploads ``setup-remote.sh`` and the
    receiver, runs the installer with ``sudo``, pins the host key and checks
    the result.  Backups then go through the forced key ->
    ``sudo -n ... --stdio`` -> receiver on ``localhost``.
    """
    from remote_deploy import ADMIN, ADMIN_KEY, BACKUP_USER, RETENTION, Deployment, create_admin
    from systemtest_lib import BtrfsFactory

    from btrfs_remote_backup.config import (
        DEFAULT_SSH_KEY,
        DEFAULT_SSH_KNOWN_HOSTS,
        Destination,
    )
    from btrfs_remote_backup.core.remote_provision import run_remote_setup
    from btrfs_remote_backup.core.setup import generate_ssh_key

    factory = BtrfsFactory(tmp_path_factory.mktemp("remote"), "remote")
    try:
        fs = factory("dest", "8G")
        root = fs.mountpoint / "btrfs-remote-backup"
        create_admin()
        key, _public = generate_ssh_key(DEFAULT_SSH_KEY)
        destination = Destination(
            type="ssh",
            path=root,
            host="localhost",
            port=22,
            user=BACKUP_USER,
            key=key,
            known_hosts=DEFAULT_SSH_KNOWN_HOSTS,
        )
        result = run_remote_setup(
            admin=f"{ADMIN}@localhost",
            admin_key=ADMIN_KEY,
            destination=destination,
            public_key=Path(f"{key}.pub"),
            retention=RETENTION,
            echo=lambda line: print(f"remote setup: {line}"),
        )
        assert not result.errors, result.errors
        assert not result.warnings, result.warnings
        yield Deployment(
            fs=fs,
            root=root,
            key=key,
            known_hosts=DEFAULT_SSH_KNOWN_HOSTS,
            port=22,
            setup_messages=tuple(str(m) for m in result.messages),
        )
    finally:
        factory.cleanup()


@pytest.fixture
def preserve(tmp_path):
    """Put files a test changes back in place (content, owner, mode)."""
    saved: list[tuple[Path, Path, os.stat_result]] = []

    def save(path: Path) -> Path:
        copy = tmp_path / f"preserved-{len(saved)}-{path.name}"
        shutil.copy2(path, copy)
        saved.append((path, copy, path.stat()))
        return path

    yield save
    for path, copy, st in reversed(saved):
        shutil.copy2(copy, path)
        os.chown(path, st.st_uid, st.st_gid)
        os.chmod(path, stat.S_IMODE(st.st_mode))


@pytest.fixture
def remote_env(deployed_remote, btrfs_factory, tmp_path, request):
    """A source backed up over SSH into the shared deployment.

    Each test uses its own source name, so tests never see each other's
    snapshots.  The clock starts near real time because the receiver's own
    prune evaluates snapshot ages against its real clock.
    """
    import hashlib
    from datetime import datetime, timedelta

    from systemtest_lib import BackupEnv, FakeClock

    name = "t-" + hashlib.sha1(request.node.nodeid.encode()).hexdigest()[:10]
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    clock = FakeClock(datetime.now().replace(microsecond=0) - timedelta(hours=24))
    return BackupEnv(
        btrfs_factory("src"),
        deployed_remote.root,
        state_dir,
        name=name,
        destination=deployed_remote.destination(),
        clock=clock,
    )


@pytest.fixture
def daemon_env(btrfs_factory):
    """The installed daemon, backing up a fresh source to a local destination.

    State and lock use the daemon's real locations (its unit can write only
    there and below /mnt); the history is wiped so each test starts empty.
    """
    from daemon_env import TIMER_DROPIN_DIR, DaemonEnv
    from service_lib import CONFIG, DAEMON, STATE_DIR, TIMER
    from systemtest_lib import run

    run(["systemctl", "stop", DAEMON, TIMER], check=False)
    saved = CONFIG.read_bytes() if CONFIG.exists() else None
    for name in ("state.db", "state.db-wal", "state.db-shm"):
        (STATE_DIR / name).unlink(missing_ok=True)
    dest = btrfs_factory("dest")
    env = DaemonEnv(btrfs_factory("src"), dest / "backups", STATE_DIR, dest_fs=dest)
    try:
        yield env
    finally:
        run(["systemctl", "stop", TIMER, "btrfs-remote-backup.service"], check=False)
        run(["systemctl", "stop", DAEMON], check=False)
        run(["systemctl", "reset-failed", DAEMON, "btrfs-remote-backup.service"], check=False)
        for dropin in TIMER_DROPIN_DIR.glob("*.conf"):
            dropin.unlink()
        run(["systemctl", "daemon-reload"])
        if saved is not None:
            CONFIG.write_bytes(saved)


@pytest.fixture(scope="session")
def alice():
    """alice's active local seat session (polkit allow_active applies)."""
    from service_lib import SessionAgent

    agent = SessionAgent("alice")
    agent.install()
    return agent
