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


# ---- wifi SSID listing (settings window) --------------------------------


def _run_result(stdout="", returncode=0):
    from types import SimpleNamespace

    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")


def test_list_wifi_ssids_scans_and_finds_networks_on_the_first_try():
    from btrfs_remote_backup.gui.settings import list_wifi_ssids

    list_calls = {"n": 0}
    commands = []
    sleeps = []

    def fake_run(cmd, **kwargs):
        del kwargs
        commands.append(list(cmd))
        if "rescan" in cmd:
            return _run_result()
        list_calls["n"] += 1
        if list_calls["n"] > 1:  # only the post-rescan poll sees networks
            return _run_result("CafeWifi\nHomeNet\nHomeNet\n")
        return _run_result("")

    ssids = list_wifi_ssids(run=fake_run, sleep=sleeps.append)

    assert ssids == ["CafeWifi", "HomeNet"]
    assert any("rescan" in cmd for cmd in commands), "a cold cache must trigger a scan"
    assert sleeps, "the cached list must be polled after the scan"


def test_list_wifi_ssids_uses_cached_results_without_rescan():
    from btrfs_remote_backup.gui.settings import list_wifi_ssids

    commands = []

    def fake_run(cmd, **kwargs):
        del kwargs
        commands.append(list(cmd))
        return _run_result("HomeNet\n")

    ssids = list_wifi_ssids(run=fake_run, sleep=lambda _s: None)

    assert ssids == ["HomeNet"]
    assert not any("rescan" in cmd for cmd in commands)


def test_list_wifi_ssids_degrades_to_empty_list_on_errors():
    from btrfs_remote_backup.gui.settings import list_wifi_ssids

    def fake_run(cmd, **kwargs):
        del cmd, kwargs
        raise FileNotFoundError("nmcli")

    assert list_wifi_ssids(run=fake_run, sleep=lambda _s: None) == []


# ---- remote setup helpers -----------------------------------------------


def test_shows_config_permission_error_detects_the_check_result():
    from btrfs_remote_backup.gui.remote_setup import shows_config_permission_error

    reported = (
        "[2026-10-08 20:39:09] [ERROR] daemon operation failed: "
        "[Errno 13] Permission denied: '/etc/btrfs-remote-backup/config.toml'"
    )
    assert shows_config_permission_error(reported) is True
    assert shows_config_permission_error("config version 2: OK\n") is False
    assert shows_config_permission_error("") is False
    assert shows_config_permission_error("Permission denied: /run/lock") is False


def test_save_setup_result_updates_readable_config(tmp_path, monkeypatch):
    from btrfs_remote_backup.gui import remote_setup

    config_path = tmp_path / "config.toml"
    config_path.write_text(
        "version = 2\n"
        "[[source]]\n"
        f'subvolume = "{tmp_path / "home"}"\n'
        'name = "home"\n'
        "enabled = true\n"
        "[destination]\n"
        'type = "local"\n'
        f'path = "{tmp_path / "old-dest"}"\n'
        "[retention.remote]\n"
        "keep_daily = 7\n"
        "[retention.local]\n"
        "keep_snapshots = 3\n"
    )
    written = {}
    monkeypatch.setattr(
        "btrfs_remote_backup.gui.auth_helper.write_file_privileged",
        lambda path_str, content: written.update({path_str: content}),
    )

    remote_setup.save_setup_result(
        {"type": "ssh", "host": "backup.example", "port": 2222},
        {"keep_all_hours": 1, "keep_hourly": 2, "keep_daily": 3,
         "keep_weekly": 4, "keep_monthly": 5, "keep_yearly": 6},
        config_path=config_path,
    )

    content = written[str(config_path)]
    assert 'host = "backup.example"' in content
    assert "port = 2222" in content
    assert 'name = "home"' in content, "existing sources must be kept"
    assert "keep_daily = 3" in content, "working retention must be applied"


def test_save_setup_result_writes_fresh_config_when_unreadable(tmp_path, monkeypatch):
    from btrfs_remote_backup.gui import remote_setup

    config_path = tmp_path / "config.toml"
    config_path.write_text("version = 2\n[[source]]\n")  # broken/unusable
    written = {}
    monkeypatch.setattr(
        "btrfs_remote_backup.gui.auth_helper.write_file_privileged",
        lambda path_str, content: written.update({path_str: content}),
    )

    remote_setup.save_setup_result(
        {"type": "ssh", "host": "backup.example", "user": "btrfs-backup"},
        {},
        config_path=config_path,
    )

    content = written[str(config_path)]
    assert 'host = "backup.example"' in content
    assert "version = 2" in content
    assert "[[source]]" in content
