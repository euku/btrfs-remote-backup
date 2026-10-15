"""S1: the whole backup transaction against the kernel, local destination.

The real job manager runs in-process against loopback Btrfs filesystems.  An
injected clock gives every run a distinct snapshot name an hour apart, so
retention can be exercised without waiting.
"""

from __future__ import annotations

import os

import pytest
from systemtest_lib import (
    is_readonly,
    received_uuid_of,
    run,
    tree_digest,
    uuid_of,
    write_random,
)

pytestmark = pytest.mark.systemtest


def change(env, step: int) -> None:
    (env.live / "docs" / f"note-{step}.txt").write_text(f"change {step}\n")
    (env.live / "docs" / "readme.txt").write_text(f"hello btrfs, version {step}\n")


def assert_backed_up(env, result) -> None:
    """The destination snapshot equals the local one and keeps its lineage."""
    assert result.ok, result.message
    local = env.local_dir / result.snapshot_name
    final = env.dest_dir / result.snapshot_name
    assert tree_digest(final) == tree_digest(local)
    assert received_uuid_of(final) == uuid_of(local)
    assert env.incoming() == []


def test_full_send_roundtrip(local_env):
    result = local_env.backup()
    assert result.ok, result.message
    assert result.strategy == "full"
    [name] = local_env.dest_names()
    assert name == result.snapshot_name
    assert tree_digest(local_env.dest_dir / name) == tree_digest(local_env.live)


def test_local_destination_space_is_measured_and_cached(local_env):
    from btrfs_remote_backup.core.remote import describe_destination
    from btrfs_remote_backup.core.space import load_space, parse_filesystem_usage

    manager = local_env.manager()
    [result] = manager.run_sync()
    assert result.ok, result.message
    status = manager.status.as_dict()
    real = parse_filesystem_usage(
        run(["btrfs", "filesystem", "usage", "-b", str(local_env.dest_root)]).stdout
    )
    assert real is not None
    # The size is fixed; used and free move with the filesystem's own writes.
    assert int(status["space_size"]) == real[0], status
    assert 0 < int(status["space_used"]) and 0 < int(status["space_avail"]) <= real[0]
    cached = load_space(
        local_env.state_dir / "destination-space.json",
        describe_destination(manager.config.destination),
    )
    assert cached is not None and cached.size == real[0]


def test_received_uuid_survives_finalize(local_env):
    # The single most valuable test of the project: receive into incoming/,
    # re-snapshot read-only, delete incoming.  If received_uuid were lost the
    # run would still look green, and every later backup would need a full
    # send.
    result = local_env.backup()
    assert result.ok, result.message
    local = local_env.local_dir / result.snapshot_name
    final = local_env.dest_dir / result.snapshot_name
    assert received_uuid_of(final) == uuid_of(local)
    assert is_readonly(final)
    assert local_env.incoming() == []


def test_incremental_send_accepted(local_env):
    first = local_env.backup()
    assert first.ok, first.message
    change(local_env, 1)
    second = local_env.backup()
    assert second.strategy == "incremental"
    assert second.parent_name == first.snapshot_name
    assert_backed_up(local_env, second)
    assert tree_digest(local_env.dest_dir / second.snapshot_name) == tree_digest(local_env.live)


def test_incremental_chain_of_five(local_env):
    previous = local_env.backup()
    assert previous.strategy == "full"
    for step in range(1, 6):
        change(local_env, step)
        result = local_env.backup()
        # No silent fallback to a full send anywhere in the chain.
        assert result.strategy == "incremental", (step, result.message)
        assert result.parent_name == previous.snapshot_name
        assert_backed_up(local_env, result)
        previous = result
    assert [run.strategy for run in local_env.runs()] == ["full"] + ["incremental"] * 5


def test_only_changed_data_transferred(local_env):
    write_random(local_env.live / "data" / "big.bin", 16 * 1024 * 1024)
    assert local_env.backup().ok
    (local_env.live / "docs" / "small-change.txt").write_text("a few bytes\n")
    assert local_env.backup().strategy == "incremental"
    full, incremental = local_env.runs()
    assert full.bytes_sent > 16 * 1024 * 1024
    assert incremental.bytes_sent < 256 * 1024, incremental.bytes_sent


def test_parent_selected_by_uuid_not_name(local_env):
    first = local_env.backup()
    assert first.ok, first.message
    # Rename the destination copy to another (older) timestamp name: the
    # name is an opaque label, the received_uuid still matches.
    renamed = local_env.dest_dir / "2020-01-01_00-00-00"
    os.rename(local_env.dest_dir / first.snapshot_name, renamed)
    change(local_env, 1)
    second = local_env.backup()
    assert second.strategy == "incremental", second.message
    assert second.parent_name == first.snapshot_name
    assert_backed_up(local_env, second)


def test_same_name_with_other_uuid_is_not_a_parent(local_env):
    first = local_env.backup()
    assert first.ok, first.message
    # Replace the local snapshot by an unrelated one under the same name.
    local = local_env.local_dir / first.snapshot_name
    run(["btrfs", "subvolume", "delete", local])
    run(["btrfs", "subvolume", "snapshot", "-r", local_env.live, local])
    change(local_env, 1)
    second = local_env.backup(behaviour={"allow_full_send": "never"})
    assert second.status == "needs-full-send", second
    assert local_env.dest_names() == [first.snapshot_name]


@pytest.mark.parametrize("mode", ["never", "ask"])
def test_parent_missing_needs_full(local_env, mode):
    result = local_env.backup(behaviour={"allow_full_send": mode})
    assert result.status == "needs-full-send"
    assert "a full send is required" in (result.message or "")
    # Refused before any stream started, and nothing is left behind.
    [record] = local_env.runs()
    assert record.status == "needs-full-send"
    assert not record.bytes_sent
    assert local_env.dest_names() == []
    assert local_env.incoming() == []
    assert local_env.local_names() == []


def test_explicit_full_send_succeeds_when_refused_otherwise(local_env):
    assert local_env.backup(behaviour={"allow_full_send": "never"}).status == "needs-full-send"
    result = local_env.backup(force_full=True, behaviour={"allow_full_send": "never"})
    assert result.ok, result.message
    assert result.strategy == "full"
    assert_backed_up(local_env, result)


def test_retention_deletes_real_subvolumes(local_env):
    policy = {
        "remote": {"keep_all_hours": 2, "keep_hourly": 0, "keep_daily": 0,
                   "keep_weekly": 0, "keep_monthly": 0, "keep_yearly": 0},
        "local": {"keep_snapshots": 2},
    }
    names = []
    for step in range(5):
        change(local_env, step)
        result = local_env.backup(retention=policy)
        assert result.ok, result.message
        names.append(result.snapshot_name)
    # Runs one hour apart: the keep-all window of 2 h holds the last three.
    assert local_env.dest_names() == names[2:]
    assert local_env.local_names() == names[3:]
    on_disk = local_env.dest.mountpoint
    from systemtest_lib import subvolume_paths

    dest_subvolumes = subvolume_paths(local_env.dest)
    for name in names[:2]:
        assert f"backups/live/{name}" not in dest_subvolumes
    for name in names[2:]:
        assert f"backups/live/{name}" in dest_subvolumes
    assert (on_disk / "backups" / "live").is_dir()


def test_retention_never_deletes_the_next_parent(local_env):
    # The strictest policy possible still keeps the snapshot just sent, and
    # with it the parent of the next incremental send.
    nothing = {
        "remote": {"keep_all_hours": 0, "keep_hourly": 0, "keep_daily": 0,
                   "keep_weekly": 0, "keep_monthly": 0, "keep_yearly": 0},
        "local": {"keep_snapshots": 1},
    }
    first = local_env.backup(retention=nothing)
    change(local_env, 1)
    second = local_env.backup(retention=nothing)
    assert second.strategy == "incremental", second.message
    assert second.pruned_remote == (first.snapshot_name,)
    assert local_env.dest_names() == [second.snapshot_name]
    assert local_env.local_names() == [second.snapshot_name]
    change(local_env, 2)
    third = local_env.backup(retention=nothing)
    assert third.strategy == "incremental", third.message
    assert_backed_up(local_env, third)


def test_snapshots_are_readonly(local_env):
    result = local_env.backup()
    assert result.ok, result.message
    for snapshot in (local_env.local_dir / result.snapshot_name,
                     local_env.dest_dir / result.snapshot_name):
        assert is_readonly(snapshot)
        with pytest.raises(OSError) as excinfo:
            (snapshot / "docs" / "readme.txt").write_text("tampered\n")
        assert excinfo.value.errno == 30  # EROFS
        with pytest.raises(OSError):
            (snapshot / "new-file").write_text("x")


def test_nested_subvolumes(local_env):
    # A snapshot does not descend into nested subvolumes.  Locally the nested
    # subvolume leaves an empty directory; btrfs send does not even carry
    # that, so the backup has nothing there.  README.md says so.
    nested = local_env.live / "nested"
    run(["btrfs", "subvolume", "create", nested])
    (nested / "inside.txt").write_text("not part of the parent's snapshot\n")
    result = local_env.backup()
    assert result.ok, result.message
    local = local_env.local_dir / result.snapshot_name / "nested"
    assert local.is_dir() and list(local.iterdir()) == []
    assert not (local_env.dest_dir / result.snapshot_name / "nested").exists()
    assert (local_env.dest_dir / result.snapshot_name / "docs" / "readme.txt").is_file()
