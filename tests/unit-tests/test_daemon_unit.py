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
    for source in ("install.sh", "packaging/build-package.sh"):
        text = (REPO / source).read_text()
        assert "btrfs-remote-backup.timer.d" in text, source
        assert re.search(r"(install -dm755|mkdir -p)[^\n]*btrfs-remote-backup", text), source
