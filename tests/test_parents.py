from datetime import datetime, timedelta
from pathlib import Path

from btrfs_remote_backup.core.parents import explain_no_parent, resolve_parent
from btrfs_remote_backup.core.snapshots import Snapshot, format_timestamp

NOW = datetime(2026, 9, 5, 12, 0, 0)


def make(moment: datetime, uuid: str | None, location: str) -> Snapshot:
    name = format_timestamp(moment)
    return Snapshot(
        source="home",
        name=name,
        created=moment,
        path=Path(f"/{location}/home/{name}"),
        uuid=uuid,
        location=location,
    )


def test_picks_newest_common_uuid():
    local = [
        make(NOW - timedelta(hours=1), "uuid-b", "local"),
        make(NOW - timedelta(hours=2), "uuid-a", "local"),
    ]
    remote = [
        make(NOW - timedelta(hours=1), "uuid-b", "remote"),
        make(NOW - timedelta(hours=2), "uuid-a", "remote"),
    ]
    match = resolve_parent(local, remote)
    assert match is not None
    assert match.uuid == "uuid-b"
    assert match.local.created > local[1].created


def test_matches_across_differing_names():
    """A renamed remote directory must still match, via received_uuid."""
    local = [make(NOW - timedelta(hours=5), "uuid-x", "local")]
    remote = [make(NOW - timedelta(days=2), "uuid-x", "remote")]
    match = resolve_parent(local, remote)
    assert match is not None
    assert match.local.name != match.remote.name
    assert match.uuid == "uuid-x"


def test_same_name_but_different_uuid_is_not_a_parent():
    """The bug the shell script had: identical names, unrelated subvolumes."""
    moment = NOW - timedelta(hours=3)
    local = [make(moment, "uuid-local", "local")]
    remote = [make(moment, "uuid-remote", "remote")]
    assert local[0].name == remote[0].name
    assert resolve_parent(local, remote) is None


def test_no_remote_snapshots():
    local = [make(NOW, "uuid-a", "local")]
    assert resolve_parent(local, []) is None
    assert "no snapshots" in explain_no_parent(local, [])


def test_remote_without_received_uuid_is_unusable():
    local = [make(NOW, "uuid-a", "local")]
    remote = [make(NOW, None, "remote")]
    assert resolve_parent(local, remote) is None
    assert "received_uuid" in explain_no_parent(local, remote)


def test_diverged_sides_explanation():
    local = [make(NOW, "uuid-a", "local")]
    remote = [make(NOW - timedelta(days=1), "uuid-z", "remote")]
    assert resolve_parent(local, remote) is None
    assert "diverged" in explain_no_parent(local, remote)


def test_missing_local_snapshots_explanation():
    remote = [make(NOW, "uuid-a", "remote")]
    assert "no local snapshots" in explain_no_parent([], remote)
