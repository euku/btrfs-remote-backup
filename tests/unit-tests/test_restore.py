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


def test_file_restore_keeps_holes(service, tmp_path, monkeypatch):
    # Regression (system test S4 test_restore_sparse_file): rsync without
    # --sparse wrote a sparse disk image out in full.
    calls: list[list[str]] = []
    real_run = service.runner.run

    def run(argv, **kwargs):
        if argv[0] == "rsync":
            calls.append(argv)
            return None
        return real_run(argv, **kwargs)

    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(service.runner, "run", run)
    service.restore_paths("home", SNAP, ["photo.jpg"], tmp_path / "restored")
    [argv] = calls
    assert argv[0] == "rsync" and "--sparse" in argv and "-aHAX" in argv


def test_restore_subvolume_beside_the_local_snapshot_of_the_same_name(setup, monkeypatch):
    # Regression (system test S4 test_restore_subvolume_roundtrip): btrfs
    # receive names the subvolume after the snapshot, and the local snapshot
    # of that name -- the next send parent -- usually still exists.
    from btrfs_remote_backup.core import transfer

    config, _snapshot = setup
    local = config.snapshot_base / "home" / SNAP
    local.mkdir(parents=True)
    received_into: list[Path] = []

    def fake_pipeline(stages, runner, **kwargs):
        target = Path(stages[-1][-1])
        received_into.append(target)
        (target / SNAP).mkdir()
        return transfer.TransferResult(0, 0, "", "")

    service = RestoreService(config, Runner())
    real_run = service.runner.run

    def fake_btrfs(argv, **kwargs):
        if argv[:3] not in (["btrfs", "subvolume", "snapshot"],
                            ["btrfs", "subvolume", "delete"]):
            return real_run(argv, **kwargs)
        if argv[2] == "snapshot":
            Path(argv[-1]).mkdir()
        elif argv[2] == "delete":
            Path(argv[-1]).rmdir()
        return None

    monkeypatch.setattr(transfer, "run_pipeline", fake_pipeline)
    monkeypatch.setattr(service.runner, "run", fake_btrfs)
    restored = service.restore_subvolume("home", SNAP)
    assert restored == config.snapshot_base / "home" / f"{SNAP}-restored"
    assert restored.is_dir() and local.is_dir()
    [staging] = received_into
    assert staging.parent == config.snapshot_base / "home" and not staging.exists()


def test_failed_subvolume_restore_leaves_nothing_behind(setup, monkeypatch):
    from btrfs_remote_backup.core import transfer

    config, _snapshot = setup
    deleted: list[str] = []

    def failing_pipeline(stages, runner, **kwargs):
        (Path(stages[-1][-1]) / SNAP).mkdir()  # a partial receive
        return transfer.TransferResult(0, 1, "", "ERROR: short read")

    service = RestoreService(config, Runner())
    real_run = service.runner.run

    def fake_run(argv, **kwargs):
        if argv[:3] != ["btrfs", "subvolume", "delete"]:
            return real_run(argv, **kwargs)
        deleted.append(argv[-1])
        Path(argv[-1]).rmdir()
        return None

    monkeypatch.setattr(transfer, "run_pipeline", failing_pipeline)
    monkeypatch.setattr(service.runner, "run", fake_run)
    with pytest.raises(RestoreError, match="restore failed"):
        service.restore_subvolume("home", SNAP)
    assert len(deleted) == 1
    assert list((config.snapshot_base / "home").iterdir()) == []
