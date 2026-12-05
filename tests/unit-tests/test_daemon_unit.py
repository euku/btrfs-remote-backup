"""The hardened daemon unit lets the daemon write what its API writes.

Regression (system test S3 test_config_changes_work_under_hardening):
``ProtectSystem=strict`` made /etc read-only for the daemon, so SetRetention
and SetSchedule -- used by the tray's settings -- failed with OSError.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from btrfs_remote_backup.config import DEFAULT_CONFIG_PATH
from btrfs_remote_backup.daemon.scheduler import OVERRIDE_DIR

REPO = Path(__file__).resolve().parents[2]


def writable_paths(unit_text: str) -> set[Path]:
    paths: set[Path] = set()
    for line in unit_text.splitlines():
        match = re.match(r"\s*ReadWritePaths=(.*)", line)
        if match:
            paths.update(Path(entry.lstrip("-")) for entry in match.group(1).split())
    return paths


@pytest.mark.parametrize("source", ["data/systemd/btrfs-remote-backup-daemon.service",
                                    "install.sh"])
def test_daemon_unit_allows_writing_config_and_schedule(source):
    paths = writable_paths((REPO / source).read_text())
    assert DEFAULT_CONFIG_PATH.parent in paths
    assert OVERRIDE_DIR in paths


def test_installers_create_the_writable_directories():
    # ReadWritePaths only applies to directories that exist at service start.
    text = (REPO / "install.sh").read_text()
    assert "btrfs-remote-backup.timer.d" in text
    assert re.search(r"(install -dm755|mkdir -p)[^\n]*btrfs-remote-backup", text)


def test_packages_create_every_writable_directory_the_unit_needs():
    # The .deb and .rpm create them through tmpfiles.d, at installation and boot.
    unit = writable_paths((REPO / "data/systemd/btrfs-remote-backup-daemon.service").read_text())
    tmpfiles = {
        Path(line.split()[1])
        for line in (REPO / "data/tmpfiles/btrfs-remote-backup.conf").read_text().splitlines()
        if line.startswith("d ")
    }
    state = Path("/var/lib/btrfs-remote-backup")
    assert {DEFAULT_CONFIG_PATH.parent, OVERRIDE_DIR, state} <= tmpfiles
    assert {path for path in unit if "btrfs-remote-backup" in str(path)} <= tmpfiles


@pytest.mark.parametrize("source", ["data/systemd/btrfs-remote-backup-daemon.service",
                                    "install.sh"])
def test_daemon_unit_lets_file_restores_write_below_home(source):
    # Regression (system test S4 test_restore_through_the_daemon_into_a_home_
    # directory): ProtectHome=read-only made every restore into /home fail.
    # ProtectHome=read-only mounts /home itself read-only, and a ReadWritePaths=
    # entry for the same path does not override it; under ProtectSystem=strict
    # a deeper ReadWritePaths= does, as for /mnt.
    text = (REPO / source).read_text()
    assert "ProtectSystem=strict" in text
    assert re.search(r"^ProtectHome=no$", text, re.MULTILINE)
    writable = writable_paths(text)
    assert Path("/home") in writable
    assert Path("/root") not in writable and Path("/") not in writable
    # /run is writable for the run lock; the users' runtime directories stay closed.
    read_only = {
        Path(entry.lstrip("-"))
        for line in re.findall(r"^\s*ReadOnlyPaths=(.*)$", text, re.MULTILINE)
        for entry in line.split()
    }
    assert Path("/run/user") in read_only


def test_daemon_writable_paths_match_the_unit():
    from btrfs_remote_backup.core.remote import DAEMON_WRITABLE_PATHS

    unit = writable_paths((REPO / "data/systemd/btrfs-remote-backup-daemon.service").read_text())
    assert set(DAEMON_WRITABLE_PATHS) <= unit
