"""S4: restoring files, subvolumes and whole machines from real backups."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest
from systemtest_lib import (
    BackupEnv,
    received_uuid_of,
    run,
    tree_digest,
    uuid_of,
    write_random,
)

pytestmark = pytest.mark.systemtest

def service(env: BackupEnv):
    from btrfs_remote_backup.restore import RestoreService

    return RestoreService(env.config())


def metadata(path: Path) -> dict[str, object]:
    """Everything a file restore must keep, for one entry."""
    st = path.lstat()
    return {
        "mode": stat.S_IMODE(st.st_mode),
        "owner": (st.st_uid, st.st_gid),
        "mtime": int(st.st_mtime),
        "acl": run(["getfacl", "--absolute-names", "--omit-header", "--physical", path]).stdout,
        "xattrs": run(["getfattr", "--absolute-names", "-d", "-m", "user.", "-h", path],
                      check=False).stdout.split("\n", 1)[-1],
    }


def add_rich_tree(env: BackupEnv) -> None:
    """Files carrying ACLs, xattrs, hardlinks, owners and holes."""
    tree = env.live / "rich"
    tree.mkdir()
    (tree / "acl.txt").write_text("acl\n")
    run(["setfacl", "-m", "u:bob:r--,g:adm:rw-", tree / "acl.txt"])
    run(["setfacl", "-d", "-m", "u:alice:rwx", tree])  # a default ACL on the directory
    (tree / "xattr.txt").write_text("xattr\n")
    run(["setfattr", "-n", "user.comment", "-v", "kept", tree / "xattr.txt"])
    (tree / "owned").write_text("owned\n")
    os.chown(tree / "owned", 4242, 4343)
    os.chmod(tree / "owned", 0o4750)
    (tree / "hard-a").write_text("one inode\n")
    os.link(tree / "hard-a", tree / "hard-b")
    (tree / "abs-link").symlink_to("/etc/hostname")
    with (tree / "sparse.img").open("wb") as handle:
        handle.seek(64 * 1024 * 1024)
        handle.write(b"end")
    os.utime(tree / "acl.txt", (1_600_000_000, 1_600_000_000))


@pytest.fixture
def rich_env(local_env):
    add_rich_tree(local_env)
    return local_env


@pytest.fixture
def rich_remote_env(remote_env):
    add_rich_tree(remote_env)
    return remote_env


def assert_metadata_restored(restored: Path, live: Path) -> None:
    for entry in ("acl.txt", "xattr.txt", "owned", "hard-a", "abs-link", "."):
        assert metadata(restored / entry) == metadata(live / entry), entry
    assert (restored / "hard-a").stat().st_ino == (restored / "hard-b").stat().st_ino
    assert os.readlink(restored / "abs-link") == "/etc/hostname"
    assert tree_digest(restored) == tree_digest(live)


def backed_up(env: BackupEnv) -> str:
    result = env.backup()
    assert result.ok, result.message
    return result.snapshot_name


def test_browse_local_snapshot(rich_env):
    name = backed_up(rich_env)
    entries = service(rich_env).browse("live", name, "rich")
    assert {e.name for e in entries} >= {"acl.txt", "xattr.txt", "owned", "hard-a", "sparse.img"}
    assert all(e.path.startswith("rich/") for e in entries)


def test_restore_preserves_metadata(rich_env, tmp_path):
    name = backed_up(rich_env)
    target = tmp_path / "restore-target"
    service(rich_env).restore_paths("live", name, ["rich"], target)
    assert_metadata_restored(target / "rich", rich_env.live / "rich")


def test_restore_sparse_file(rich_env, tmp_path):
    name = backed_up(rich_env)
    snapshot_copy = rich_env.dest_dir / name / "rich" / "sparse.img"
    # btrfs send/receive itself keeps the hole ...
    assert snapshot_copy.stat().st_blocks * 512 < 1024 * 1024
    target = tmp_path / "restore-target"
    service(rich_env).restore_paths("live", name, ["rich/sparse.img"], target)
    restored = target / "sparse.img"
    # ... and so must the file restore.
    assert restored.stat().st_size == (rich_env.live / "rich" / "sparse.img").stat().st_size
    assert restored.stat().st_blocks * 512 < 1024 * 1024, restored.stat().st_blocks


def test_restore_does_not_overwrite_without_consent(local_env, tmp_path):
    name = backed_up(local_env)
    live_file = local_env.live / "docs" / "readme.txt"
    live_file.write_text("changed after the backup\n")
    # Default target: a new "Restored <snapshot>" folder; the live file stays.
    result = service(local_env).restore_paths("live", name, ["docs/readme.txt"])
    assert result.destination.name == f"Restored {name}"
    assert (result.destination / "readme.txt").read_text() == "hello btrfs\n"
    assert live_file.read_text() == "changed after the backup\n"
    # An explicit target that already holds the file: kept, not overwritten.
    target = tmp_path / "existing"
    target.mkdir()
    (target / "readme.txt").write_text("mine\n")
    service(local_env).restore_paths("live", name, ["docs/readme.txt"], target)
    assert (target / "readme.txt").read_text() == "mine\n"
    # Only with explicit consent is the live file replaced.
    service(local_env).restore_paths("live", name, ["docs/readme.txt"], live_file, overwrite=True)
    assert live_file.read_text() == "hello btrfs\n"


def test_restore_subvolume_roundtrip(local_env):
    name = backed_up(local_env)
    restored = service(local_env).restore_subvolume("live", name)
    assert restored == local_env.snapshot_base / "live" / f"{name}-restored"
    assert tree_digest(restored) == tree_digest(local_env.dest_dir / name)
    assert run(["btrfs", "subvolume", "show", restored]).returncode == 0


def test_restore_subvolume_over_ssh(remote_env):
    env = remote_env
    name = backed_up(env)
    restored = service(env).restore_subvolume(env.name, name)
    assert tree_digest(restored) == tree_digest(env.dest_dir / name)
    assert uuid_of(restored) != uuid_of(env.dest_dir / name)


def test_bootstrap_into_fresh_filesystem(local_env, btrfs_factory):
    from btrfs_remote_backup.restore.bootstrap import BootstrapRestore

    write_random(local_env.live / "data" / "more.bin", 2 * 1024 * 1024)
    name = backed_up(local_env)
    fresh = btrfs_factory("fresh")
    bootstrap = BootstrapRestore(local_env.config(), fresh.mountpoint)
    plan = bootstrap.plan()
    assert plan.items == (("live", name),)
    [produced] = bootstrap.execute(plan)
    assert produced == fresh.mountpoint / "live" / name
    assert tree_digest(produced) == tree_digest(local_env.dest_dir / name)
    # The documented next step works: a writable copy of the received subvolume.
    run(["btrfs", "subvolume", "snapshot", produced, fresh.mountpoint / "@live"])
    (fresh.mountpoint / "@live" / "writable").write_text("yes\n")


def test_bootstrap_cli_over_ssh(remote_env, btrfs_factory, tmp_path):
    env = remote_env
    name = backed_up(env)
    config = tmp_path / "config.toml"
    from btrfs_remote_backup.core.setup import config_to_dict, render_config_toml

    config.write_text(render_config_toml(config_to_dict(env.config())))
    fresh = btrfs_factory("fresh")
    result = run(["btrfs-remote-backup", "--config", config, "bootstrap", fresh.mountpoint],
                 check=False, timeout=600)
    assert result.returncode == 0, result.stdout + result.stderr
    assert tree_digest(fresh.mountpoint / env.name / name) == tree_digest(env.dest_dir / name)


def assert_backup_after_bootstrap_is_incremental(env: BackupEnv, fresh) -> None:
    """Restore onto ``fresh``, then back up the restored machine."""
    from btrfs_remote_backup.restore.bootstrap import BootstrapRestore

    write_random(env.live / "data" / "more.bin", 2 * 1024 * 1024)
    name = backed_up(env)
    bootstrap = BootstrapRestore(env.config(), fresh.mountpoint)
    [produced] = bootstrap.execute(bootstrap.plan())
    # The documented next steps: a writable live copy, and the received
    # snapshot in the snapshot directory.
    live = fresh.mountpoint / "@live"
    snapshots = fresh.mountpoint / "snapshots"
    (snapshots / env.name).mkdir(parents=True)
    run(["btrfs", "subvolume", "snapshot", produced, live])
    parent = snapshots / env.name / name
    run(["btrfs", "subvolume", "snapshot", "-r", produced, parent])
    assert uuid_of(parent) != received_uuid_of(parent) == received_uuid_of(env.dest_dir / name)

    (live / "after-restore").write_text("new\n")
    (live / "docs" / "readme.txt").unlink()
    result = env.backup(
        paths={
            "snapshot_base": str(snapshots),
            "state": str(env.state_dir / "fresh.db"),
        },
        source=[{"subvolume": str(live), "name": env.name}],
        behaviour={"allow_full_send": "never"},
    )
    assert result.ok, result.message
    assert result.strategy == "incremental"
    assert result.parent_name == name
    assert tree_digest(env.dest_dir / result.snapshot_name) == tree_digest(
        snapshots / env.name / result.snapshot_name
    )


def test_backup_after_bootstrap_is_incremental(local_env, btrfs_factory):
    assert_backup_after_bootstrap_is_incremental(local_env, btrfs_factory("fresh"))


def test_backup_after_bootstrap_over_ssh_is_incremental(remote_env, btrfs_factory):
    assert_backup_after_bootstrap_is_incremental(remote_env, btrfs_factory("fresh"))


@pytest.mark.parametrize(
    "path",
    ["../../../../etc/passwd", "/../../etc/shadow", "docs/../../..", "link-out/shadow"],
)
def test_traversal_blocked_for_real(local_env, tmp_path, path):
    from btrfs_remote_backup.restore.service import RestoreError

    (local_env.live / "link-out").symlink_to("/etc")
    name = backed_up(local_env)
    target = tmp_path / "out"
    with pytest.raises(RestoreError):
        service(local_env).restore_paths("live", name, [path], target)
    with pytest.raises(RestoreError):
        service(local_env).browse("live", name, path)
    assert not (target / "passwd").exists() and not (target / "shadow").exists()


def test_browse_remote_snapshot(remote_env):
    # The receiver lists the directory (LIST); nothing is mounted.
    env = remote_env
    name = backed_up(env)
    entries = service(env).browse(env.name, name, "docs")
    assert {e.name for e in entries} >= {"readme.txt", "hardlink.txt"}
    assert all(e.path.startswith("docs/") for e in entries)
    # fusectl (/sys/fs/fuse/connections) is always mounted; only an sshfs mount counts.
    mount_types = [line.split()[2] for line in Path("/proc/mounts").read_text().splitlines()]
    assert not any(t.startswith("fuse.") for t in mount_types), mount_types


def test_restore_remote_file(remote_env, tmp_path):
    env = remote_env
    name = backed_up(env)
    target = tmp_path / "remote-restore"
    service(env).restore_paths(env.name, name, ["docs/readme.txt"], target)
    assert (target / "readme.txt").read_text() == "hello btrfs\n"
    assert sorted(p.name for p in target.iterdir()) == ["readme.txt"]


def test_restore_remote_preserves_metadata(rich_remote_env, tmp_path):
    # ARCHIVE carries the tree as tar: ownership, setuid, ACLs (also default
    # ACLs), xattrs, hardlinks, absolute symlinks and holes must all survive.
    env = rich_remote_env
    name = backed_up(env)
    target = tmp_path / "remote-restore"
    service(env).restore_paths(env.name, name, ["rich"], target)
    restored = target / "rich"
    assert_metadata_restored(restored, env.live / "rich")
    assert restored.joinpath("sparse.img").stat().st_blocks * 512 < 1024 * 1024


def test_remote_file_access_cannot_leave_the_snapshot(remote_env, tmp_path):
    # Attack test against the real receiver: a symlink planted in the backed-up
    # tree must not read the backup host's own files.
    from btrfs_remote_backup.restore.service import RestoreError

    env = remote_env
    (env.live / "link-out").symlink_to("/etc")
    name = backed_up(env)
    target = tmp_path / "out"
    for path in ("link-out/shadow", "link-out", "../../../etc/shadow"):
        with pytest.raises(RestoreError):
            service(env).browse(env.name, name, path)
    for path in ("link-out/shadow", "../../../etc/shadow"):
        with pytest.raises(RestoreError):
            service(env).restore_paths(env.name, name, [path], target)
    assert not (target / "shadow").exists()
    # The link itself is restored as a link.
    service(env).restore_paths(env.name, name, ["link-out"], target)
    assert os.readlink(target / "link-out") == "/etc"


def test_restore_through_the_daemon_into_a_home_directory(daemon_env):
    # The restore browser (and the Dolphin service menu) asks the daemon to
    # restore into a folder the user picked, normally below their home.
    from service_lib import call, wait_for_runs

    daemon_env.start()
    assert call("StartBackup", "asb", 0, "false").data is True
    [record] = wait_for_runs(1)
    assert record["status"] == "success", record
    target = Path("/home/alice/Restored by the daemon")
    result = call("RestorePaths", "ssassb", "live", record["snapshot"], 1, "docs", str(target),
                  "false")
    assert result.ok, result.error
    assert (target / "docs" / "readme.txt").read_text() == "hello btrfs\n"


def test_restore_cli(local_env, tmp_path):
    name = backed_up(local_env)
    config = tmp_path / "config.toml"
    from btrfs_remote_backup.core.setup import config_to_dict, render_config_toml

    config.write_text(render_config_toml(config_to_dict(local_env.config())))
    target = tmp_path / "cli-restore"
    result = run(["btrfs-remote-backup", "--config", config, "restore", "live", name,
                  "docs/readme.txt", "--target", target], check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (target / "readme.txt").read_text() == "hello btrfs\n"
