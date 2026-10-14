"""Schedule translation and run conditions."""

from __future__ import annotations

from pathlib import Path

import pytest

from btrfs_remote_backup.config import (
    Config,
    Destination,
    LocalRetention,
    RetentionPolicy,
    Schedule,
    Source,
)
from btrfs_remote_backup.daemon.scheduler import (
    calendar_expression,
    network_is_metered,
    on_ac_power,
    render_override,
    should_run_now,
    sync_timer,
)
from btrfs_remote_backup.errors import ConfigError


def test_hourly_and_daily_map_to_shorthands():
    assert calendar_expression(Schedule(mode="hourly")) == "hourly"
    assert calendar_expression(Schedule(mode="daily")) == "daily"


def test_manual_has_no_calendar():
    assert calendar_expression(Schedule(mode="manual")) is None


def test_custom_expression_passes_through():
    schedule = Schedule(mode="custom", custom="*-*-* 02:00:00")
    assert calendar_expression(schedule) == "*-*-* 02:00:00"


def test_custom_without_expression_is_an_error():
    with pytest.raises(ConfigError):
        calendar_expression(Schedule(mode="custom"))


def test_override_resets_before_setting():
    """A drop-in must clear the shipped OnCalendar or the two would stack."""
    text = render_override(Schedule(mode="daily"))
    lines = [line for line in text.splitlines() if line.startswith("OnCalendar")]
    assert lines == ["OnCalendar=", "OnCalendar=daily"]
    assert "Persistent=true" in text


def test_manual_override_leaves_calendar_empty():
    text = render_override(Schedule(mode="manual"))
    lines = [line for line in text.splitlines() if line.startswith("OnCalendar")]
    assert lines == ["OnCalendar="]


def _config(**schedule_kwargs) -> Config:
    return Config(
        sources=(Source(subvolume=Path("/home"), name="home"),),
        destination=Destination(type="local", path=Path("/mnt/b")),
        retention=RetentionPolicy(),
        local_retention=LocalRetention(),
        schedule=Schedule(**schedule_kwargs),
    )


def test_runs_when_conditions_are_met(monkeypatch):
    monkeypatch.setattr(
        "btrfs_remote_backup.daemon.scheduler.on_ac_power", lambda: True
    )
    monkeypatch.setattr(
        "btrfs_remote_backup.daemon.scheduler.network_is_metered", lambda: False
    )
    allowed, reason = should_run_now(_config())
    assert allowed and reason == ""


def test_skips_on_battery(monkeypatch):
    monkeypatch.setattr(
        "btrfs_remote_backup.daemon.scheduler.on_ac_power", lambda: False
    )
    allowed, reason = should_run_now(_config(on_ac_only=True))
    assert not allowed
    assert "battery" in reason


def test_battery_ignored_when_not_configured(monkeypatch):
    monkeypatch.setattr(
        "btrfs_remote_backup.daemon.scheduler.on_ac_power", lambda: False
    )
    monkeypatch.setattr(
        "btrfs_remote_backup.daemon.scheduler.network_is_metered", lambda: False
    )
    allowed, _ = should_run_now(_config(on_ac_only=False))
    assert allowed


def test_skips_on_metered_connection(monkeypatch):
    monkeypatch.setattr(
        "btrfs_remote_backup.daemon.scheduler.on_ac_power", lambda: True
    )
    monkeypatch.setattr(
        "btrfs_remote_backup.daemon.scheduler.network_is_metered", lambda: True
    )
    allowed, reason = should_run_now(_config(skip_if_metered=True))
    assert not allowed
    assert "metered" in reason


def test_ac_power_true_without_power_supply_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "btrfs_remote_backup.daemon.scheduler.Path",
        lambda *_a, **_k: tmp_path / "absent",
    )
    assert on_ac_power() is True


def test_ac_power_reads_mains_online(tmp_path, monkeypatch):
    supply = tmp_path / "AC"
    supply.mkdir()
    (supply / "type").write_text("Mains\n")
    (supply / "online").write_text("0\n")

    import btrfs_remote_backup.daemon.scheduler as scheduler

    monkeypatch.setattr(scheduler, "Path", lambda _p: tmp_path)
    assert scheduler.on_ac_power() is False
    (supply / "online").write_text("1\n")
    assert scheduler.on_ac_power() is True


def test_metered_check_survives_missing_nmcli(monkeypatch):
    def boom(*_args, **_kwargs):
        raise FileNotFoundError("nmcli")

    monkeypatch.setattr("subprocess.run", boom)
    assert network_is_metered() is False


# ---- keeping the timer in line with the configuration -------------------------

TIMER = "btrfs-remote-backup.timer"


def test_sync_enables_the_timer_for_a_schedule(isolated_systemd):
    assert sync_timer(Schedule(mode="hourly")) == ""
    assert "OnCalendar=hourly" in isolated_systemd.override_file.read_text()
    assert isolated_systemd.systemctl == [
        ("daemon-reload",),
        ("enable", "--now", "--no-block", TIMER),
    ]


def test_sync_disables_the_timer_for_manual(isolated_systemd):
    assert sync_timer(Schedule(mode="manual")) == ""
    assert isolated_systemd.systemctl[-1] == ("disable", "--now", "--no-block", TIMER)


def test_sync_reloads_systemd_only_when_the_drop_in_changes(isolated_systemd):
    """Every daemon start syncs; an unchanged drop-in needs no daemon-reload."""
    sync_timer(Schedule(mode="daily"))
    isolated_systemd.systemctl.clear()
    assert sync_timer(Schedule(mode="daily")) == ""
    assert isolated_systemd.systemctl == [("enable", "--now", "--no-block", TIMER)]


def test_sync_reports_an_unwritable_drop_in(isolated_systemd, monkeypatch):
    # The daemon unit once lacked ReadWritePaths for its config: the timer
    # stayed disabled and nobody was told.
    from btrfs_remote_backup.daemon import scheduler

    def read_only(self, text):
        raise OSError(30, "Read-only file system")

    monkeypatch.setattr(type(scheduler.OVERRIDE_FILE), "write_text", read_only)
    error = sync_timer(Schedule(mode="hourly"))
    assert "Read-only file system" in error
    assert not any(call[0] == "enable" for call in isolated_systemd.systemctl)


def test_sync_reports_a_failed_enable(monkeypatch):
    from btrfs_remote_backup.daemon import scheduler

    monkeypatch.setattr(scheduler, "systemctl", lambda *args: args[0] != "enable")
    assert sync_timer(Schedule(mode="hourly")) == (
        f"systemctl enable --now {TIMER} failed"
    )
