"""Qt-free helpers used by the GUI windows."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from btrfs_remote_backup.gui.history import format_run, status_icon
from btrfs_remote_backup.gui.restore_browser import (
    format_entry_size,
    format_snapshot_label,
    parent_path,
    sort_entries,
)
from btrfs_remote_backup.gui.settings import describe_config, schedule_index

NOW = datetime(2026, 9, 5, 12, 0, 0)


# ---- restore browser ----------------------------------------------------


def test_snapshot_label_today():
    label = format_snapshot_label((NOW - timedelta(hours=2)).isoformat(), NOW)
    assert label == "Today, 10:00"


def test_snapshot_label_yesterday():
    label = format_snapshot_label((NOW - timedelta(days=1)).isoformat(), NOW)
    assert label.startswith("Yesterday, ")


def test_snapshot_label_older_uses_full_date():
    label = format_snapshot_label(datetime(2026, 8, 20, 22, 41).isoformat(), NOW)
    assert "Aug 2026" in label


def test_snapshot_label_passes_through_garbage():
    assert format_snapshot_label("not-a-date", NOW) == "not-a-date"


def test_entries_sort_directories_first_then_case_insensitively():
    entries = [
        {"name": "zebra.txt", "type": "file"},
        {"name": "Apple", "type": "dir"},
        {"name": "banana.txt", "type": "file"},
        {"name": "cherry", "type": "dir"},
    ]
    assert [e["name"] for e in sort_entries(entries)] == [
        "Apple",
        "cherry",
        "banana.txt",
        "zebra.txt",
    ]


def test_directory_size_is_blank():
    assert format_entry_size({"type": "dir", "size": "4096"}) == ""


def test_file_size_is_humanized():
    assert format_entry_size({"type": "file", "size": str(1536)}) == "1.5 KB"


def test_bad_size_is_blank():
    assert format_entry_size({"type": "file", "size": "huge"}) == ""


@pytest.mark.parametrize(
    "path,expected",
    [
        ("", ""),
        ("Documents", ""),
        ("Documents/notes", "Documents"),
        ("a/b/c", "a/b"),
        ("/Documents/notes", "Documents"),
    ],
)
def test_parent_path(path, expected):
    assert parent_path(path) == expected


# ---- history ------------------------------------------------------------


def test_status_icons_are_theme_names():
    assert status_icon("success") == "dialog-ok"
    assert status_icon("failed") == "dialog-error"
    assert status_icon("needs-full-send") == "dialog-warning"
    assert status_icon("unknown-status") == "dialog-information"


def test_format_run_columns():
    when, source, status, detail = format_run(
        {
            "started": "2026-09-05T12:00:00",
            "source": "home",
            "status": "success",
            "strategy": "incremental",
            "snapshot": "2026-09-05_12-00-00",
        }
    )
    assert when == "2026-09-05 12:00:00"
    assert source == "home"
    assert status == "success"
    assert "incremental" in detail


def test_format_run_prefers_error_message():
    _when, _source, _status, detail = format_run(
        {
            "started": "2026-09-05T12:00:00",
            "source": "home",
            "status": "failed",
            "message": "transfer aborted\nsecond line",
        }
    )
    assert detail == "transfer aborted"


def test_format_run_tolerates_missing_fields():
    assert format_run({}) == ("", "", "", "")


# ---- settings -----------------------------------------------------------


@pytest.mark.parametrize(
    "mode,index", [("hourly", 0), ("daily", 1), ("manual", 2), ("custom", 3)]
)
def test_schedule_index(mode, index):
    assert schedule_index(mode) == index


def test_describe_config_rows():
    rows = dict(
        describe_config(
            {
                "destination": "ssh:/mnt/backup-disk/backup",
                "host": "backup.example.net",
                "snapshot_base": "/mnt/btrfs_snapshots",
                "allow_full_send": "ask",
                "notify": "errors",
            }
        )
    )
    assert rows["Destination"] == "ssh:/mnt/backup-disk/backup"
    assert rows["Host"] == "backup.example.net"


def test_describe_config_shows_dash_for_local():
    rows = dict(describe_config({"destination": "local:/mnt/backup", "host": ""}))
    assert rows["Host"] == "—"
