"""Tray presentation logic (Qt-free)."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from btrfs_remote_backup.gui.presenter import (
    ICON_ERROR,
    ICON_IDLE,
    ICON_PAUSED,
    ICON_RUNNING,
    ICON_WARNING,
    SNI_ACTIVE,
    SNI_NEEDS_ATTENTION,
    SNI_PASSIVE,
    StatusButtons,
    build_menu,
    build_view,
    destination_info,
    full_send_sources,
    humanize_age,
    humanize_bytes,
    humanize_duration,
    schedule_warning,
    status_buttons,
)

NOW = datetime(2026, 9, 5, 12, 0, 0)


def test_idle_recent_backup():
    view = build_view(
        {"state": "idle", "last_success": (NOW - timedelta(minutes=42)).isoformat()},
        NOW,
    )
    assert view.icon == ICON_IDLE
    assert view.status == SNI_PASSIVE
    assert "42 minutes ago" in view.tooltip
    assert view.can_backup and not view.can_cancel


def test_running_shows_active_and_allows_cancel():
    view = build_view(
        {"state": "running", "source": "home", "message": "sending data"}, NOW
    )
    assert view.icon == ICON_RUNNING
    assert view.status == SNI_ACTIVE
    assert "Backing up home" in view.tooltip
    assert view.can_cancel and not view.can_backup


def test_running_with_byte_progress():
    view = build_view(
        {
            "state": "running",
            "source": "home",
            "current": str(3 * 1024**3),
            "total": str(8 * 1024**3),
        },
        NOW,
    )
    assert "3.0 GB of 8.0 GB" in view.tooltip


def test_error_state_needs_attention():
    view = build_view(
        {
            "state": "error",
            "last_error": "transfer aborted\ndetail",
            "ever_ran": "true",
        },
        NOW,
    )
    assert view.icon == ICON_ERROR
    assert view.status == SNI_NEEDS_ATTENTION
    assert view.tooltip == "Backup failed: transfer aborted"


def test_error_after_previous_success_is_a_failed_backup():
    view = build_view(
        {
            "state": "error",
            "last_error": "transfer aborted",
            "last_success": (NOW - timedelta(hours=2)).isoformat(),
        },
        NOW,
    )
    assert view.icon == ICON_ERROR
    assert view.title == "Backup failed"


def test_error_without_any_run_is_not_reported_as_failed_backup():
    """A missing config or a first failed attempt is 'never ran', not
    'Backup failed' -- nothing has actually run yet."""
    view = build_view(
        {
            "state": "error",
            "last_error": "configuration file not found: /etc/btrfs-remote-backup/config.toml",
            "ever_ran": "false",
        },
        NOW,
    )
    assert view.icon == ICON_WARNING
    assert view.status == SNI_NEEDS_ATTENTION
    assert view.title == "Backup has never run"
    assert view.tooltip.startswith("Backup has never run: configuration file not found")


def test_error_without_history_defaults_to_never_ran():
    view = build_view({"state": "error", "last_error": "service unknown"}, NOW)
    assert view.title == "Backup has never run"


def test_needs_attention_state():
    view = build_view(
        {"state": "needs-attention", "last_error": "something else"}, NOW
    )
    assert view.icon == ICON_WARNING
    assert view.status == SNI_NEEDS_ATTENTION
    assert not view.needs_full_send


def test_needs_full_send_flags_full_send_prompt():
    view = build_view(
        {"state": "needs-attention",
         "last_error": "root: needs-full-send -- a full send is required for 'root'"},
        NOW,
    )
    assert view.needs_full_send
    assert "full send" in view.title.lower()


def test_full_send_sources_lists_only_the_affected_sources():
    last_error = (
        "root: a full send is required for 'root' because the destination holds "
        "no snapshots for this source yet.; home: ssh: connection refused; "
        "data: a full send is required for 'data' because x.; "
        "root: a full send is required for 'root' because y."
    )
    assert full_send_sources(last_error) == ["root", "data"]
    assert full_send_sources("home: ssh: connection refused") == []


def test_menu_labelled_for_full_send():
    menu = build_menu(
        {"state": "needs-attention",
         "last_error": "root: needs-full-send -- a full send is required for 'root'"},
        NOW,
    )
    entries = dict((a, (lbl, en)) for a, lbl, en in menu.entries())
    assert "Full Send" in entries["backup"][0]
    assert entries["backup"][1] is True


def test_paused_state():
    view = build_view(
        {"state": "paused", "paused_until": (NOW + timedelta(hours=1)).isoformat()}, NOW
    )
    assert view.icon == ICON_PAUSED
    assert view.is_paused
    assert "13:00" in view.tooltip


def test_stale_backup_warns_even_when_idle():
    view = build_view(
        {"state": "idle", "last_success": (NOW - timedelta(days=3)).isoformat()}, NOW
    )
    assert view.icon == ICON_WARNING
    assert view.status == SNI_NEEDS_ATTENTION
    assert "3 days ago" in view.tooltip


def test_never_backed_up_warns():
    view = build_view({"state": "idle", "last_success": ""}, NOW)
    assert view.icon == ICON_WARNING
    assert "No backup yet" in view.tooltip


def test_unparsable_timestamp_is_treated_as_missing():
    view = build_view({"state": "idle", "last_success": "not-a-date"}, NOW)
    assert view.icon == ICON_WARNING


@pytest.mark.parametrize(
    "moment,expected",
    [
        (None, "Never"),
        (NOW - timedelta(seconds=10), "Just now"),
        (NOW - timedelta(minutes=1), "1 minute ago"),
        (NOW - timedelta(minutes=42), "42 minutes ago"),
        (NOW - timedelta(hours=3), "3 hours ago"),
        (NOW - timedelta(days=1), "Yesterday, 12:00"),
        (NOW - timedelta(days=3), "3 days ago"),
    ],
)
def test_humanize_age(moment, expected):
    assert humanize_age(moment, NOW) == expected


def test_humanize_age_far_past_uses_absolute_date():
    assert "2025" in humanize_age(datetime(2025, 1, 2, 8, 30), NOW)


@pytest.mark.parametrize(
    "count,expected",
    [
        (0, "0 B"),
        (512, "512 B"),
        (1536, "1.5 KB"),
        (5 * 1024**2, "5.0 MB"),
        (3 * 1024**3, "3.0 GB"),
    ],
)
def test_humanize_bytes(count, expected):
    assert humanize_bytes(count) == expected


@pytest.mark.parametrize(
    "seconds,expected",
    [(5, "5s"), (90, "1 min"), (3700, "1 h 1 min")],
)
def test_humanize_duration(seconds, expected):
    assert humanize_duration(seconds) == expected


def test_menu_while_idle():
    model = build_menu(
        {"state": "idle", "last_success": (NOW - timedelta(minutes=5)).isoformat()}, NOW
    )
    ids = [entry[0] for entry in model.entries()]
    assert "backup" in ids
    assert "cancel" not in ids
    assert "pause" in ids
    assert ids[-1] == "quit"
    assert "5 minutes ago" in model.last_backup_label


def test_menu_while_running_offers_cancel():
    model = build_menu({"state": "running", "source": "home"}, NOW)
    entries = dict((e[0], e[2]) for e in model.entries())
    assert entries["cancel"] is True
    assert entries["backup"] is False
    # Restoring during a transfer would fight for the destination.
    assert entries["restore"] is False


def test_menu_while_paused_offers_resume():
    model = build_menu({"state": "paused"}, NOW)
    ids = [entry[0] for entry in model.entries()]
    assert "resume" in ids
    assert "pause" not in ids


def test_menu_header_is_disabled():
    model = build_menu({"state": "idle"}, NOW)
    action_id, label, enabled = model.entries()[0]
    assert action_id == "header"
    assert enabled is False
    assert label.startswith("Last backup:")


# ---- destination health display ---------------------------------------------


def test_destination_info_states():
    assert destination_info({}) == ""
    assert destination_info({"destination_check": "pending"}) == ""
    assert destination_info({"destination_check": "reachable"}) == "Destination: reachable"
    info = destination_info(
        {
            "destination_check": "failed",
            "destination_error": "destination not reachable: ssh://x\nPermission denied",
        }
    )
    assert info == "Destination check failed: destination not reachable: ssh://x"


def test_build_view_appends_failed_destination_to_tooltip():
    view = build_view(
        {
            "state": "idle",
            "last_success": (NOW - timedelta(minutes=5)).isoformat(),
            "destination_check": "failed",
            "destination_error": "Permission denied (publickey).",
        },
        NOW,
    )
    assert view.destination_info == "Destination check failed: Permission denied (publickey)."
    assert view.tooltip.endswith("Destination check failed: Permission denied (publickey).")


def test_build_view_keeps_tooltip_clean_when_reachable():
    view = build_view(
        {
            "state": "idle",
            "last_success": (NOW - timedelta(minutes=5)).isoformat(),
            "destination_check": "reachable",
        },
        NOW,
    )
    assert view.destination_info == "Destination: reachable"
    assert "Destination" not in view.tooltip


def test_setup_required_offers_no_backup():
    view = build_view({"state": "setup-required"}, NOW)
    assert view.title == "Setup required"
    assert view.status == SNI_NEEDS_ATTENTION
    assert view.can_backup is False
    assert status_buttons(view) == StatusButtons()
    menu = build_menu({"state": "setup-required"}, NOW)
    enabled = {action_id: on for action_id, _label, on in menu.entries()}
    assert enabled["backup"] is False
    assert enabled["restore"] is False
    assert enabled["history"] is False
    assert enabled["pause"] is False
    assert enabled["settings"] is True


def test_schedule_warning_appears_in_the_tooltip():
    status = {
        "state": "idle",
        "last_success": (NOW - timedelta(minutes=5)).isoformat(),
        "schedule_error": "systemctl enable --now btrfs-remote-backup.timer failed\nmore",
    }
    warning = "Automatic backups are off: systemctl enable --now btrfs-remote-backup.timer failed"
    assert schedule_warning(status) == warning
    assert build_view(status, NOW).tooltip.endswith(warning)
    assert schedule_warning({"state": "idle"}) == ""


def test_space_info_shows_cached_figures_and_their_age():
    from btrfs_remote_backup.gui.presenter import space_info

    assert space_info({}) == ""
    assert space_info({"space_size": "", "space_used": "", "space_avail": ""}) == ""
    now = datetime(2026, 10, 15, 12, 0)
    status = {
        "space_size": str(1024**4),
        "space_used": str(256 * 1024**3),
        "space_avail": str(768 * 1024**3),
        "space_checked": (now - timedelta(minutes=5)).isoformat(),
    }
    assert space_info(status, now) == (
        "Backup disk: Size 1.0 TB, used 256 GB (25%), available 768 GB (checked: 5 minutes ago)"
    )
