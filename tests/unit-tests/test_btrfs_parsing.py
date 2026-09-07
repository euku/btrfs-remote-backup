from pathlib import Path

import pytest

from btrfs_remote_backup.core.btrfs import parse_subvolume_show
from btrfs_remote_backup.core.snapshots import (
    Snapshot,
    format_timestamp,
    is_snapshot_name,
    parse_timestamp,
    sort_newest_first,
)
from btrfs_remote_backup.errors import BtrfsError

SENDER_OUTPUT = """\
/mnt/btrfs_snapshots/home/2026-09-05_11-00-00
\tName: \t\t\t2026-09-05_11-00-00
\tUUID: \t\t\t7b1e3a9c-1111-4a2b-9c3d-000000000001
\tParent UUID: \t\tdca01234-2222-4a2b-9c3d-000000000002
\tReceived UUID: \t\t-
\tCreation time: \t\t2026-09-05 11:00:00 +0200
\tSubvolume ID: \t\t512
\tGeneration: \t\t99
\tFlags: \t\t\treadonly
"""

RECEIVER_OUTPUT = """\
/mnt/backup-disk/backup/home/2026-09-05_11-00-00
\tName: \t\t\t2026-09-05_11-00-00
\tUUID: \t\t\tffffffff-3333-4a2b-9c3d-000000000003
\tParent UUID: \t\t-
\tReceived UUID: \t\t7b1e3a9c-1111-4a2b-9c3d-000000000001
\tFlags: \t\t\treadonly
"""


def test_parses_sender_side():
    info = parse_subvolume_show(SENDER_OUTPUT)
    assert info.uuid == "7b1e3a9c-1111-4a2b-9c3d-000000000001"
    assert info.parent_uuid == "dca01234-2222-4a2b-9c3d-000000000002"
    assert info.received_uuid is None
    assert info.read_only is True
    assert info.is_received is False
    assert info.identity_uuid() == info.uuid


def test_parses_receiver_side():
    info = parse_subvolume_show(RECEIVER_OUTPUT)
    assert info.is_received is True
    # The identity used for parent matching is the sender's UUID.
    assert info.identity_uuid() == "7b1e3a9c-1111-4a2b-9c3d-000000000001"


def test_sender_and_receiver_identities_match():
    sender = parse_subvolume_show(SENDER_OUTPUT)
    receiver = parse_subvolume_show(RECEIVER_OUTPUT)
    assert sender.identity_uuid() == receiver.identity_uuid()


def test_dash_uuid_becomes_none():
    info = parse_subvolume_show(SENDER_OUTPUT)
    assert info.received_uuid is None


def test_missing_uuid_raises():
    with pytest.raises(BtrfsError):
        parse_subvolume_show("/some/path\n\tName: x\n")


def test_explicit_path_wins():
    info = parse_subvolume_show(SENDER_OUTPUT, Path("/override"))
    assert info.path == Path("/override")


@pytest.mark.parametrize(
    "name,valid",
    [
        ("2026-09-05_11-00-00", True),
        ("2026-09-05_11-00", False),
        ("transfer", False),
        ("2026-13-45_99-99-99", False),
        ("snapshot-2026-09-05_11-00-00", False),
    ],
)
def test_snapshot_name_recognition(name, valid):
    assert is_snapshot_name(name) is valid


def test_timestamp_roundtrip():
    parsed = parse_timestamp("2026-09-05_11-00-00")
    assert parsed is not None
    assert format_timestamp(parsed) == "2026-09-05_11-00-00"


def test_snapshot_from_path_rejects_non_snapshot_dir():
    assert Snapshot.from_path("home", Path("/snaps/home/transfer")) is None


def test_snapshot_from_path_accepts_timestamp_dir():
    snapshot = Snapshot.from_path("home", Path("/snaps/home/2026-09-05_11-00-00"))
    assert snapshot is not None
    assert snapshot.source == "home"
    assert snapshot.created.hour == 11


def test_sort_newest_first():
    paths = [
        "/s/2026-09-01_00-00-00",
        "/s/2026-09-05_00-00-00",
        "/s/2026-09-03_00-00-00",
    ]
    snaps = [Snapshot.from_path("home", Path(p)) for p in paths]
    ordered = sort_newest_first([s for s in snaps if s])
    assert [s.name for s in ordered] == [
        "2026-09-05_00-00-00",
        "2026-09-03_00-00-00",
        "2026-09-01_00-00-00",
    ]
