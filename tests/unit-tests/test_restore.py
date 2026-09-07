"""Restore service: browsing, path safety and file restore."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from btrfs_remote_backup.config import (
    Config,
    Destination,
    LocalRetention,
    RetentionPolicy,
    Source,
)
from btrfs_remote_backup.core.runner import Runner
from btrfs_remote_backup.core.snapshots import format_timestamp
from btrfs_remote_backup.restore import RestoreError, RestoreService
from btrfs_remote_backup.restore.service import _safe_join

NOW = datetime(2026, 9, 5, 12, 0, 0)
SNAP = format_timestamp(NOW)


@pytest.fixture
def setup(tmp_path):
    """A local destination holding one snapshot with a small file tree."""
    dest = tmp_path / "dest"
    snapshot = dest / "home" / SNAP
    (snapshot / "Documents" / "notes").mkdir(parents=True)
    (snapshot / "Documents" / "report.txt").write_text("quarterly report")
    (snapshot / "Documents" / "notes" / "todo.md").write_text("- restore test")
    (snapshot / "photo.jpg").write_bytes(b"\xff\xd8\xff" + b"0" * 100)

    config = Config(
        snapshot_base=tmp_path / "snaps",
        state_path=tmp_path / "state.db",
        lock_path=tmp_path / "run.lock",
        sources=(Source(subvolume=tmp_path / "live", name="home"),),
        destination=Destination(type="local", path=dest),
        retention=RetentionPolicy(),
        local_retention=LocalRetention(),
    )
    return config, snapshot


@pytest.fixture
def service(setup):
    config, _ = setup
    return RestoreService(config, Runner())


def test_list_snapshots(service):
    snapshots = service.list_snapshots("home")
    assert [s.name for s in snapshots] == [SNAP]


def test_list_snapshots_newest_first(setup):
    config, snapshot = setup
    older = snapshot.parent / "2026-09-01_08-00-00"
    older.mkdir()
    service = RestoreService(config, Runner())
    names = [s.name for s in service.list_snapshots("home")]
    assert names == [SNAP, "2026-09-01_08-00-00"]


def test_browse_root(service):
    entries = service.browse("home", SNAP)
    names = [e.name for e in entries]
    # Directories sort before files.
    assert names == ["Documents", "photo.jpg"]
    assert entries[0].is_dir
    assert entries[1].size > 100


def test_browse_subdirectory(service):
    entries = service.browse("home", SNAP, "Documents")
    assert [e.name for e in entries] == ["notes", "report.txt"]
    assert entries[1].path == "Documents/report.txt"


def test_browse_unknown_snapshot_is_rejected(service):
    with pytest.raises(RestoreError, match="no snapshot"):
        service.browse("home", "2099-01-01_00-00-00")


def test_browse_file_is_rejected(service):
    with pytest.raises(RestoreError, match="not a directory"):
        service.browse("home", SNAP, "photo.jpg")


def test_snapshot_path_validates_against_inventory(service):
    with pytest.raises(RestoreError, match="no snapshot"):
        service.snapshot_path("home", "../../etc")


def test_safe_join_blocks_traversal(tmp_path):
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    assert _safe_join(root, "sub") == (root / "sub").resolve()
    with pytest.raises(RestoreError, match="escapes the snapshot"):
        _safe_join(root, "../../etc/passwd")


def test_safe_join_ignores_leading_slash(tmp_path):
    root = tmp_path / "root"
    (root / "etc").mkdir(parents=True)
    assert _safe_join(root, "/etc") == (root / "etc").resolve()


def test_browse_rejects_traversal(service):
    with pytest.raises(RestoreError, match="escapes the snapshot"):
        service.browse("home", SNAP, "../../..")


def test_restore_file_into_new_folder(service, tmp_path):
    target = tmp_path / "restored"
    result = service.restore_paths(
        "home", SNAP, ["Documents/report.txt"], target
    )
    assert result.destination == target
    assert (target / "report.txt").read_text() == "quarterly report"
    assert result.restored == ("Documents/report.txt",)


def test_restore_directory_recursively(service, tmp_path):
    target = tmp_path / "restored"
    service.restore_paths("home", SNAP, ["Documents"], target)
    assert (target / "Documents" / "report.txt").exists()
    assert (target / "Documents" / "notes" / "todo.md").exists()


def test_restore_multiple_paths(service, tmp_path):
    target = tmp_path / "restored"
    result = service.restore_paths(
        "home", SNAP, ["Documents/report.txt", "photo.jpg"], target
    )
    assert len(result.restored) == 2
    assert (target / "report.txt").exists()
    assert (target / "photo.jpg").exists()


def test_restore_rejects_empty_selection(service, tmp_path):
    with pytest.raises(RestoreError, match="no paths selected"):
        service.restore_paths("home", SNAP, [], tmp_path)


def test_restore_missing_path_is_reported(service, tmp_path):
    with pytest.raises(RestoreError, match="does not exist"):
        service.restore_paths("home", SNAP, ["nope.txt"], tmp_path)


def test_restore_defaults_to_home_folder(service, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    (tmp_path / "home").mkdir()
    result = service.restore_paths("home", SNAP, ["photo.jpg"])
    assert result.destination.name == f"Restored {SNAP}"
    assert (result.destination / "photo.jpg").exists()


def test_local_mount_is_used_in_place(setup):
    from btrfs_remote_backup.restore import SnapshotMount

    config, snapshot = setup
    service = RestoreService(config, Runner())
    with SnapshotMount(service.destination, snapshot) as root:
        assert root == snapshot


def test_remote_mount_requires_sshfs(tmp_path, monkeypatch):
    from btrfs_remote_backup.restore import SnapshotMount

    config = Destination(type="ssh", host="backup.example.net", path=Path("/mnt/b"))
    from btrfs_remote_backup.core.remote import make_destination

    destination = make_destination(config, Runner())
    monkeypatch.setattr("shutil.which", lambda name: None)
    with pytest.raises(RestoreError, match="sshfs is required"):
        with SnapshotMount(destination, Path("/mnt/b/home/x")):
            pass
