"""Tests for the cached destination space (core/space.py)."""

from datetime import datetime
from pathlib import Path

from btrfs_remote_backup.core.space import (
    EMPTY_SPACE_FIELDS,
    DestinationSpace,
    format_space,
    load_space,
    parse_space_fields,
    save_space,
    space_cache_path,
    space_from_status,
)

CHECKED = datetime(2026, 10, 15, 12, 30)
SPACE = DestinationSpace(size=2 * 1024**4, used=1024**4 + 512 * 1024**3, avail=512 * 1024**3,
                         checked=CHECKED)
DEST = "ssh://btrfs-backup@nas:22/srv/backup"


def test_parse_space_fields_accepts_only_three_non_negative_integers():
    assert parse_space_fields(["10", "4", "6"], CHECKED) == DestinationSpace(10, 4, 6, CHECKED)
    for fields in (["10", "4"], ["a", "4", "6"], ["10", "-4", "6"], ["1.5", "1", "1"]):
        assert parse_space_fields(fields, CHECKED) is None


def test_cache_round_trip_is_tied_to_the_destination(tmp_path):
    path = tmp_path / "destination-space.json"
    save_space(path, DEST, SPACE)
    assert load_space(path, DEST) == SPACE
    # Another destination's figures are not shown for this one.
    assert load_space(path, "ssh://btrfs-backup@other:22/srv/backup") is None
    # The world-readable cache does not name the host or path.
    assert "nas" not in path.read_text()
    assert oct(path.stat().st_mode & 0o777) == "0o644"


def test_missing_or_corrupt_cache_reads_as_unknown(tmp_path):
    path = tmp_path / "destination-space.json"
    assert load_space(path, DEST) is None
    for text in ("", "{", "[]", '{"destination": 1}', '{"size": "x"}'):
        path.write_text(text)
        assert load_space(path, DEST) is None


def test_unwritable_cache_is_ignored(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("")
    save_space(blocker / "destination-space.json", DEST, SPACE)  # no exception
    assert list(tmp_path.iterdir()) == [blocker]


def test_cache_lives_beside_the_state_database():
    assert space_cache_path(Path("/var/lib/brb/state.db")) == Path(
        "/var/lib/brb/destination-space.json"
    )
    assert space_cache_path(Path(":memory:")) is None


def test_status_fields_round_trip():
    assert space_from_status(SPACE.as_dict()) == SPACE
    assert space_from_status(EMPTY_SPACE_FIELDS) is None
    assert space_from_status({}) is None


def test_format_space():
    assert format_space(SPACE) == "Size 2.0 TB, used 1.5 TB (75%), available 512 GB"
    assert "(0%)" in format_space(DestinationSpace(0, 0, 0, CHECKED))


# `btrfs filesystem usage -b` as btrfs-progs 6.x prints it (tabs included).
USAGE = """Overall:
    Device size:\t\t\t  1073741824
    Device allocated:\t\t   125829120
    Device unallocated:\t\t   947912704
    Device missing:\t\t\t           0
    Device slack:\t\t\t           0
    Used:\t\t\t\t      393216
    Free (estimated):\t\t   953810944\t(min: 479854592)
    Free (statfs, df):\t\t   953745408
    Data ratio:\t\t\t\t        1.00
    Metadata ratio:\t\t\t        2.00
    Global reserve:\t\t\t     5767168\t(used: 0)
    Multiple profiles:\t\t\t          no

Data,single: Size:8388608, Used:0 (0.00%)
   /dev/loop0\t     8388608

Metadata,DUP: Size:51380224, Used:180224 (0.35%)
   /dev/loop0\t   102760448
"""


def test_parse_filesystem_usage_reads_the_overall_block():
    from btrfs_remote_backup.core.space import parse_filesystem_usage

    assert parse_filesystem_usage(USAGE) == (1073741824, 393216, 953810944)


def test_parse_filesystem_usage_rejects_incomplete_or_odd_output():
    from btrfs_remote_backup.core.space import parse_filesystem_usage

    assert parse_filesystem_usage("") is None
    assert parse_filesystem_usage(USAGE.replace("Free (estimated)", "Free")) is None
    # Without -b the figures carry units and are not byte counts.
    assert parse_filesystem_usage(USAGE.replace("1073741824", "1.00GiB")) is None
    assert parse_filesystem_usage("ERROR: not a btrfs filesystem: /mnt\n") is None
