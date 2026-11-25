"""Restore service: browsing, path safety and file restore."""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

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
from btrfs_remote_backup.restore.bootstrap import BootstrapRestore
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


def test_browse_lists_symlinks_as_links(setup):
    config, snapshot = setup
    (snapshot / "docs-link").symlink_to("Documents")
    (snapshot / "dangling").symlink_to("/nonexistent/target")
    entries = RestoreService(config, Runner()).browse("home", SNAP)
    # A link to a folder is not browsed into, and a dangling one still shows.
    assert [(e.name, e.as_dict()["type"]) for e in entries] == [
        ("Documents", "dir"), ("dangling", "link"), ("docs-link", "link"),
        ("photo.jpg", "file"),
    ]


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


# ---- SSH destination: LIST and ARCHIVE through the real receiver ------------
#
# A fake ``ssh`` starts an isolated copy of the receiver (fake btrfs, see
# test_remote_helper), so the client wrapper, the protocol and GNU tar on both
# ends run for real.


@pytest.fixture
def remote(tmp_path, monkeypatch):
    from test_remote_helper import isolated_helper

    script, env = isolated_helper(tmp_path)
    ssh = tmp_path / "bin" / "ssh"
    ssh.write_text(f'#!/usr/bin/env bash\nexec "{script}" --stdio\n')
    ssh.chmod(0o755)
    monkeypatch.setenv("PATH", env["PATH"])
    snapshot = tmp_path / "root" / "home" / SNAP
    (snapshot / "Documents" / "notes").mkdir(parents=True)
    (snapshot / "Documents" / "report.txt").write_text("quarterly report")
    (snapshot / "Documents" / "notes" / "todo.md").write_text("- restore test")
    (snapshot / "Documents" / "notes" / "report.txt").write_text("other report")
    (snapshot / "photo.jpg").write_bytes(b"\xff\xd8\xff" + b"0" * 100)
    (snapshot / "abs-link").symlink_to("/etc")
    key = tmp_path / "id_ed25519"
    key.write_text("fake key\n")
    config = Config(
        snapshot_base=tmp_path / "snaps",
        state_path=tmp_path / "state.db",
        lock_path=tmp_path / "run.lock",
        sources=(Source(subvolume=tmp_path / "live", name="home"),),
        destination=Destination(
            type="ssh", host="backup.example.net", user="btrfs-backup", key=key,
            path=Path("/srv/backup"),
        ),
        retention=RetentionPolicy(),
        local_retention=LocalRetention(),
    )
    return RestoreService(config, Runner())


def test_browse_remote_lists_through_the_receiver(remote):
    entries = remote.browse("home", SNAP)
    assert [(e.name, e.kind) for e in entries] == [
        ("Documents", "dir"), ("abs-link", "link"), ("photo.jpg", "file"),
    ]
    docs = remote.browse("home", SNAP, "/Documents/")
    assert [e.path for e in docs] == [
        "Documents/notes", "Documents/report.txt",
    ]
    assert docs[1].size == len("quarterly report")


def test_browse_remote_rejects_traversal_before_asking(remote):
    with pytest.raises(RestoreError, match="escapes the snapshot"):
        remote.browse("home", SNAP, "Documents/../../..")


def test_browse_remote_reports_the_receivers_refusal(remote):
    with pytest.raises(RestoreError, match="not a directory"):
        remote.browse("home", SNAP, "photo.jpg")


def test_restore_remote_file_and_folder(remote, tmp_path):
    target = tmp_path / "restored"
    result = remote.restore_paths("home", SNAP, ["Documents/report.txt", "Documents/notes"],
                                  target)
    assert result.restored == ("Documents/report.txt", "Documents/notes")
    assert (target / "report.txt").read_text() == "quarterly report"
    assert (target / "notes" / "todo.md").read_text() == "- restore test"
    # The private staging folder is gone.
    assert sorted(p.name for p in target.iterdir()) == ["notes", "report.txt"]


def test_restore_remote_same_names_do_not_mix(remote, tmp_path):
    # Two selections with one name: the first wins, as for a local destination.
    target = tmp_path / "restored"
    remote.restore_paths(
        "home", SNAP, ["Documents/report.txt", "Documents/notes/report.txt"], target
    )
    assert (target / "report.txt").read_text() == "quarterly report"


def test_restore_remote_keeps_existing_files_without_overwrite(remote, tmp_path):
    target = tmp_path / "restored"
    target.mkdir()
    (target / "report.txt").write_text("mine")
    remote.restore_paths("home", SNAP, ["Documents/report.txt"], target)
    assert (target / "report.txt").read_text() == "mine"
    live = tmp_path / "live-report.txt"
    live.write_text("changed")
    remote.restore_paths("home", SNAP, ["Documents/report.txt"], live, overwrite=True)
    assert live.read_text() == "quarterly report"
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".btrfs-")] == []


def test_restore_remote_symlink_stays_a_link(remote, tmp_path):
    target = tmp_path / "restored"
    remote.restore_paths("home", SNAP, ["abs-link"], target)
    assert (target / "abs-link").is_symlink()
    assert (target / "abs-link").readlink() == Path("/etc")


def test_restore_remote_missing_path_cleans_up(remote, tmp_path):
    target = tmp_path / "restored"
    with pytest.raises(RestoreError, match="path not found in snapshot"):
        remote.restore_paths("home", SNAP, ["Documents/missing.txt"], target)
    assert list(target.iterdir()) == []


def test_restore_remote_refuses_the_snapshot_root(remote, tmp_path):
    with pytest.raises(RestoreError, match="restore the subvolume instead"):
        remote.restore_paths("home", SNAP, ["/"], tmp_path / "restored")


def test_restore_remote_needs_a_helper_with_file_access(remote, tmp_path, monkeypatch):
    from btrfs_remote_backup.core import remote as remote_module

    monkeypatch.setattr(remote_module, "FILE_ACCESS_HELPER_VERSION", "9.0.0")
    with pytest.raises(RestoreError, match="cannot browse or restore single files"):
        remote.browse("home", SNAP)
    with pytest.raises(RestoreError, match="run the remote setup again"):
        remote.restore_paths("home", SNAP, ["photo.jpg"], tmp_path / "restored")


def test_default_target_and_owner_come_from_the_caller(setup, tmp_path):
    config, _ = setup
    service = RestoreService(config, Runner())
    home = tmp_path / "alice"
    home.mkdir()
    owner = (os.getuid(), os.getgid())
    result = service.restore_paths("home", SNAP, ["photo.jpg"], home=home, owner=owner)
    assert result.destination == home / f"Restored {SNAP}"
    stat = result.destination.stat()
    assert (stat.st_uid, stat.st_gid) == owner


def test_copy_never_follows_a_staged_symlink(service, tmp_path):
    staged = tmp_path / "staged"
    staged.mkdir()
    (staged / "link").symlink_to("/etc")
    out = tmp_path / "out"
    service._copy(staged / "link", out, overwrite=False)
    assert out.is_symlink() and out.readlink() == Path("/etc")


def test_plain_copy_fallback_keeps_existing_files(service, tmp_path, monkeypatch):
    # Without rsync the fallback replaced existing files although the restore
    # promised --ignore-existing, and failed on an existing folder.
    monkeypatch.setattr("shutil.which", lambda name: None)
    target = tmp_path / "restored"
    (target / "Documents").mkdir(parents=True)
    (target / "Documents" / "report.txt").write_text("mine")
    service.restore_paths("home", SNAP, ["Documents"], target)
    assert (target / "Documents" / "report.txt").read_text() == "mine"
    assert (target / "Documents" / "notes" / "todo.md").exists()


@pytest.fixture
def two_sources(tmp_path):
    """Root and home, backed up by one run: both snapshots carry its timestamp."""
    dest = tmp_path / "dest"
    for source in ("root", "home"):
        (dest / source / SNAP).mkdir(parents=True)
    config = Config(
        snapshot_base=tmp_path / "snaps",
        state_path=tmp_path / "state.db",
        lock_path=tmp_path / "run.lock",
        sources=(
            Source(subvolume=Path("/"), name="root"),
            Source(subvolume=Path("/home"), name="home"),
        ),
        destination=Destination(type="local", path=dest),
        retention=RetentionPolicy(),
        local_retention=LocalRetention(),
    )
    target = tmp_path / "target"
    target.mkdir()
    return BootstrapRestore(config, target, Runner()), target


@pytest.fixture
def fake_receive(monkeypatch):
    """``btrfs receive`` as it behaves: it refuses a name that already exists."""

    def run_pipeline(stages, runner):
        snapshot, directory = Path(stages[0][-1]), Path(stages[-1][-1])
        try:
            (directory / snapshot.name).mkdir()
        except FileExistsError:
            return SimpleNamespace(ok=False, receive_stderr="File exists", send_stderr="")
        return SimpleNamespace(ok=True, receive_stderr="", send_stderr="")

    monkeypatch.setattr("btrfs_remote_backup.restore.bootstrap.run_pipeline", run_pipeline)


def test_bootstrap_receives_equally_named_snapshots(two_sources, fake_receive):
    # All sources went into one directory, so the second receive failed.
    bootstrap, target = two_sources
    produced = bootstrap.execute(bootstrap.plan())
    assert produced == [target / "root" / SNAP, target / "home" / SNAP]
    assert all(path.is_dir() for path in produced)


def test_bootstrap_checks_every_target_before_the_first_transfer(two_sources, fake_receive):
    bootstrap, target = two_sources
    (target / "home" / SNAP).mkdir(parents=True)
    with pytest.raises(RestoreError, match="already exists"):
        bootstrap.execute(bootstrap.plan())
    assert not (target / "root").exists()


def test_bootstrap_next_steps_use_the_subvolume_names_of_the_restored_fstab(two_sources):
    bootstrap, target = two_sources
    etc = target / "root" / SNAP / "etc"
    etc.mkdir(parents=True)
    (etc / "fstab").write_text(
        "# UUID=x / btrfs subvol=commented 0 0\n"
        "UUID=1 /boot/efi vfat umask=0077 0 2\n"
        "UUID=2 / btrfs subvol=/@rootfs,compress=zstd:1 0 0\n"
        "UUID=2 /home btrfs compress=zstd:1,subvol=@homes 0 0\n"
    )
    steps = bootstrap.next_steps(bootstrap.plan())
    assert f"snapshot {target}/root/{SNAP} {target}/@rootfs\n" in steps
    assert f"snapshot {target}/home/{SNAP} {target}/@homes\n" in steps


def test_bootstrap_next_steps_keep_the_snapshots_as_parents(two_sources):
    bootstrap, target = two_sources
    steps = bootstrap.next_steps(bootstrap.plan())
    for source in ("root", "home"):
        directory = f"/mnt/root{bootstrap.config.snapshot_base}/{source}"
        assert f"mkdir -p {directory}\n" in steps
        assert f"snapshot -r {target}/{source}/{SNAP} {directory}/{SNAP}\n" in steps


@pytest.mark.parametrize("fstab", [None, "UUID=2 / btrfs subvol=../../etc 0 0\n"])
def test_bootstrap_next_steps_fall_back_to_the_usual_names(two_sources, fstab):
    bootstrap, target = two_sources
    if fstab is not None:
        etc = target / "root" / SNAP / "etc"
        etc.mkdir(parents=True)
        (etc / "fstab").write_text(fstab)
    steps = bootstrap.next_steps(bootstrap.plan())
    assert f"{target}/@\n" in steps
    assert f"{target}/@home\n" in steps
