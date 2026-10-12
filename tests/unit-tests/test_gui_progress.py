"""Status-window logic that needs no display: sampling, axes, buttons, inventory."""

from __future__ import annotations

from dataclasses import replace

from btrfs_remote_backup.gui.history import build_inventory, describe_counts, status_icon
from btrfs_remote_backup.gui.presenter import build_view, status_buttons
from btrfs_remote_backup.gui.progress import (
    SpeedSampler,
    TransferMonitor,
    chart_title,
    nice_ceiling,
    progress_title,
    speed_axis,
    stall_warning,
    time_axis,
)
from btrfs_remote_backup.gui.window_state import state_file

# ---- speed sampling --------------------------------------------------------


def test_sampler_yields_one_speed_per_poll():
    sampler = SpeedSampler()
    assert sampler.sample(100.0, 0) == 0.0
    assert sampler.sample(101.0, 2048) == 2048.0
    assert sampler.sample(102.0, 3072) == 1024.0
    assert [round(ago) for ago, _ in sampler.points(102.0)] == [2, 1, 0]


def test_stuck_counter_reads_as_zero_and_stalled():
    sampler = SpeedSampler()
    sampler.sample(0.0, 0)
    sampler.sample(1.0, 4096)
    for t in range(2, 40):
        assert sampler.sample(float(t), 4096) == 0.0
    assert sampler.current == 0.0
    assert sampler.stalled_for(39.0) == 38.0



def test_monitor_shows_the_last_second_not_an_average():
    monitor = TransferMonitor()
    base = {"state": "running", "source": "home", "stage": "transfer"}
    monitor.update(0.0, {**base, "bytes_sent": "0", "disk_written": "0"})
    # Page-cache burst, then the stream stalls while the disk keeps writing.
    burst = monitor.update(1.0, {**base, "bytes_sent": "500", "disk_written": "10"})
    assert (burst.speed, burst.disk_speed) == (500.0, 10.0)
    stall = monitor.update(2.0, {**base, "bytes_sent": "500", "disk_written": "20"})
    assert (stall.speed, stall.disk_speed) == (0.0, 10.0)
    assert stall.has_disk
    assert [bps for _ago, bps in monitor.chart_points(2.0, stall)] == [0.0, 10.0, 10.0]


def test_monitor_without_disk_counter_uses_the_stream():
    monitor = TransferMonitor()
    monitor.update(0.0, {"bytes_sent": "0", "disk_written": ""})
    figures = monitor.update(1.0, {"bytes_sent": "300", "disk_written": ""})
    assert figures.disk_speed is None and not figures.has_disk
    assert [bps for _ago, bps in monitor.chart_points(1.0, figures)] == [0.0, 300.0]


def test_a_writing_disk_is_not_a_stalled_transfer():
    monitor = TransferMonitor()
    base = {"stage": "transfer", "bytes_sent": "100"}
    for t in range(40):
        figures = monitor.update(float(t), {**base, "disk_written": str(t * 1000)})
    assert figures.stalled == 0.0
    assert stall_warning(figures) is None


def test_stall_warning_after_thirty_quiet_seconds():
    monitor = TransferMonitor()
    for t in range(32):
        figures = monitor.update(float(t), {"stage": "transfer", "bytes_sent": "100"})
    assert "No data has been transferred for 0:31" in stall_warning(figures)
    assert stall_warning(replace(figures, paused=True)) is None
    assert stall_warning(replace(figures, stage="finalize")) is None


def test_progress_title():
    monitor = TransferMonitor()
    figures = monitor.update(0.0, {"source": "home", "message": "checking"})
    assert progress_title(figures) == "Backing up home — checking"
    assert progress_title(replace(figures, paused=True)) == "Backing up home — paused"
    assert progress_title(replace(figures, source="", message="")) == "Backing up"


def test_chart_title_names_what_is_plotted():
    assert chart_title(False, 60) == "Speed (last 60 seconds):"
    assert chart_title(True, 60) == "Written to disk (last 60 seconds):"

def test_counter_restart_for_the_next_source_is_not_negative():
    sampler = SpeedSampler()
    sampler.sample(0.0, 10_000)
    assert sampler.sample(1.0, 500) == 0.0
    assert sampler.sample(2.0, 1500) == 1000.0


def test_samples_older_than_the_window_are_dropped():
    sampler = SpeedSampler(window=60)
    for t in range(0, 120):
        sampler.sample(float(t), t * 10)
    points = sampler.points(119.0)
    assert len(points) == 61
    assert points[0][0] == 60.0 and points[-1][0] == 0.0


# ---- chart axes ------------------------------------------------------------


def test_speed_axis_is_round_and_covers_the_peak():
    mib = 1024 * 1024
    ticks = speed_axis(5.6 * mib)
    assert ticks == [0, 2.5 * mib, 5 * mib, 7.5 * mib, 10 * mib]
    assert nice_ceiling(3.3) == 5
    assert speed_axis(0)[-1] == 2 * 1024  # an idle chart still has a readable scale


def test_time_axis_spans_the_last_minute():
    assert time_axis() == [(60, "-60s"), (45, "-45s"), (30, "-30s"), (15, "-15s"), (0, "now")]


# ---- status window buttons -------------------------------------------------


def test_running_backup_offers_cancel_and_transfer_pause():
    buttons = status_buttons(build_view({"state": "running", "source": "home"}))
    assert buttons.cancel and buttons.pause_transfer
    assert not buttons.resume_transfer
    assert not buttons.backup and not buttons.pause_schedule and not buttons.resume_schedule


def test_paused_transfer_offers_resume():
    view = build_view({"state": "running", "source": "home", "transfer_paused": "true"})
    assert view.is_transfer_paused
    assert "paused" in view.title
    buttons = status_buttons(view)
    assert buttons.cancel and buttons.resume_transfer and not buttons.pause_transfer


def test_idle_offers_schedule_pause_and_paused_offers_resume():
    idle = status_buttons(build_view({"state": "idle"}))
    assert idle.backup and idle.pause_schedule and not idle.cancel
    paused = status_buttons(build_view({"state": "paused"}))
    assert paused.resume_schedule and not paused.pause_schedule


def test_unreachable_service_offers_no_controls():
    buttons = status_buttons(build_view({"state": "running"}), reachable=False)
    assert buttons == type(buttons)()


# ---- snapshot inventory ----------------------------------------------------


def _row(source, location, name, error=""):
    created = f"{name[:10]}T{name[11:].replace('-', ':')}" if name else ""
    return {"source": source, "location": location, "name": name,
            "created": created, "path": "", "error": error}


def test_inventory_merges_both_sides_per_snapshot():
    inventory = build_inventory([
        _row("root", "local", "2026-09-05_11-00-00"),
        _row("root", "remote", "2026-09-05_11-00-00"),
        _row("root", "remote", "2026-09-04_10-00-00"),
        _row("home", "local", "2026-09-05_11-00-00"),
        _row("home", "remote", "", error="host unreachable"),
    ])
    assert [(r.source, r.created, r.local, r.destination) for r in inventory.rows] == [
        ("root", "2026-09-05 11:00:00", True, True),
        ("root", "2026-09-04 10:00:00", False, True),
        ("home", "2026-09-05 11:00:00", True, False),
    ]
    assert inventory.errors == [("home", "remote", "host unreachable")]
    assert inventory.counts == {"root": (1, 2), "home": (1, 0)}
    assert describe_counts(inventory).startswith("root: 1 local, 2 on the destination")


def test_new_run_statuses_have_icons():
    assert status_icon("cancelled") == "process-stop"
    assert status_icon("interrupted") == "dialog-warning"


# ---- window state ----------------------------------------------------------


def test_window_state_lives_in_the_user_config_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert state_file() == tmp_path / "btrfs-remote-backup" / "gui-state.ini"
