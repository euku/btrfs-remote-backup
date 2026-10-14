"""Daemon entry point: --oneshot behaviour and run conditions."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from btrfs_remote_backup.daemon import main as daemon_main
from btrfs_remote_backup.daemon.manager import JobManager
from btrfs_remote_backup.daemon.notify import should_notify
from btrfs_remote_backup.job import JobResult

NOW = datetime(2026, 9, 5, 12, 0, 0)

CONFIG_TEMPLATE = """\
version = 2
[paths]
snapshot_base = "{base}/snaps"
state = "{base}/state.db"
lock = "{base}/run.lock"
[[source]]
subvolume = "{base}/live/home"
name = "home"
[destination]
type = "local"
local_path = "{base}/dest"
[behaviour]
notify = "{notify}"
"""


@pytest.fixture
def config_path(tmp_path):
    def make(notify: str = "errors") -> str:
        (tmp_path / "live" / "home").mkdir(parents=True, exist_ok=True)
        (tmp_path / "dest").mkdir(exist_ok=True)
        path = tmp_path / "config.toml"
        path.write_text(CONFIG_TEMPLATE.format(base=tmp_path, notify=notify))
        return str(path)

    return make


@pytest.fixture
def no_notifications(monkeypatch):
    sent: list[tuple[str, str, bool]] = []
    monkeypatch.setattr(
        daemon_main,
        "notify",
        lambda summary, body="", is_error=False: sent.append((summary, body, is_error)),
    )
    return sent


def _args(**overrides):
    import argparse

    defaults = dict(ignore_conditions=True, oneshot=True, config=None, verbose=False)
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def test_oneshot_succeeds(config_path, monkeypatch, no_notifications):
    from btrfs_remote_backup.config import load_config

    monkeypatch.setattr(
        "btrfs_remote_backup.daemon.manager.BackupJob.run",
        lambda self: JobResult(source=self.source.name, status="success"),
    )
    manager = JobManager(load_config(Path(config_path())), clock=lambda: NOW)
    assert daemon_main.run_oneshot(_args(), manager) == 0


def test_oneshot_reports_failure(config_path, monkeypatch, no_notifications):
    from btrfs_remote_backup.config import load_config

    monkeypatch.setattr(
        "btrfs_remote_backup.daemon.manager.BackupJob.run",
        lambda self: JobResult(source=self.source.name, status="failed", message="boom"),
    )
    manager = JobManager(load_config(Path(config_path())), clock=lambda: NOW)
    assert daemon_main.run_oneshot(_args(), manager) == 1
    assert no_notifications
    summary, body, is_error = no_notifications[0]
    assert is_error and "boom" in body


def test_oneshot_notifies_on_success_when_configured(
    config_path, monkeypatch, no_notifications
):
    from btrfs_remote_backup.config import load_config

    monkeypatch.setattr(
        "btrfs_remote_backup.daemon.manager.BackupJob.run",
        lambda self: JobResult(source=self.source.name, status="success"),
    )
    manager = JobManager(load_config(Path(config_path(notify="all"))), clock=lambda: NOW)
    daemon_main.run_oneshot(_args(), manager)
    assert no_notifications[0][0] == "Backup complete"


def test_oneshot_is_silent_on_success_by_default(
    config_path, monkeypatch, no_notifications
):
    from btrfs_remote_backup.config import load_config

    monkeypatch.setattr(
        "btrfs_remote_backup.daemon.manager.BackupJob.run",
        lambda self: JobResult(source=self.source.name, status="success"),
    )
    manager = JobManager(load_config(Path(config_path())), clock=lambda: NOW)
    daemon_main.run_oneshot(_args(), manager)
    assert no_notifications == []


def test_oneshot_skips_when_paused(config_path, monkeypatch):
    from btrfs_remote_backup.config import load_config

    ran: list[str] = []
    monkeypatch.setattr(
        "btrfs_remote_backup.daemon.manager.BackupJob.run",
        lambda self: ran.append(self.source.name),
    )
    manager = JobManager(load_config(Path(config_path())), clock=lambda: NOW)
    manager.pause(None)
    assert daemon_main.run_oneshot(_args(), manager) == 0
    assert ran == []


def test_oneshot_honours_run_conditions(config_path, monkeypatch):
    from btrfs_remote_backup.config import load_config

    ran: list[str] = []
    monkeypatch.setattr(
        "btrfs_remote_backup.daemon.manager.BackupJob.run",
        lambda self: ran.append(self.source.name),
    )
    monkeypatch.setattr(
        daemon_main, "should_run_now", lambda _config: (False, "running on battery")
    )
    manager = JobManager(load_config(Path(config_path())), clock=lambda: NOW)
    assert daemon_main.run_oneshot(_args(ignore_conditions=False), manager) == 0
    assert ran == []


def test_ignore_conditions_overrides_the_check(config_path, monkeypatch, no_notifications):
    from btrfs_remote_backup.config import load_config

    monkeypatch.setattr(
        "btrfs_remote_backup.daemon.manager.BackupJob.run",
        lambda self: JobResult(source=self.source.name, status="success"),
    )
    monkeypatch.setattr(
        daemon_main, "should_run_now", lambda _config: (False, "running on battery")
    )
    manager = JobManager(load_config(Path(config_path())), clock=lambda: NOW)
    assert daemon_main.run_oneshot(_args(ignore_conditions=True), manager) == 0


def test_missing_config_exits_nonzero(tmp_path):
    assert daemon_main.main(["--oneshot", "-c", str(tmp_path / "absent.toml")]) == 1


@pytest.mark.parametrize(
    "policy,is_error,expected",
    [
        ("never", True, False),
        ("never", False, False),
        ("errors", True, True),
        ("errors", False, False),
        ("all", True, True),
        ("all", False, True),
    ],
)
def test_should_notify(policy, is_error, expected):
    assert should_notify(policy, is_error) is expected


def test_parser_accepts_expected_flags():
    args = daemon_main.build_parser().parse_args(
        ["--oneshot", "--no-polkit", "--session-bus", "-v"]
    )
    assert args.oneshot and args.no_polkit and args.session_bus and args.verbose


def test_service_without_config_waits_for_setup(tmp_path, monkeypatch):
    # Regression: the daemon exited, so systemd restarted it every 10 s and
    # no client could reach it to learn that setup is needed.
    served: list[JobManager] = []

    async def fake_serve(_args, manager):
        served.append(manager)
        return 0

    monkeypatch.setattr(daemon_main, "serve", fake_serve)
    absent = tmp_path / "absent.toml"
    assert daemon_main.main(["--session-bus", "-c", str(absent)]) == 0
    [manager] = served
    assert manager.configured is False
    assert manager.config_path == absent
    assert manager.status.state.value == "setup-required"


def test_service_start_applies_the_configured_schedule(config_path, monkeypatch, isolated_systemd):
    # Regression: only the settings window ever enabled the timer, so a
    # configured machine could run for days without an automatic backup.
    served: list[JobManager] = []

    async def fake_serve(_args, manager):
        served.append(manager)
        return 0

    monkeypatch.setattr(daemon_main, "serve", fake_serve)
    monkeypatch.setattr(JobManager, "start_destination_check", lambda self: None)
    assert daemon_main.main(["--session-bus", "-c", config_path()]) == 0
    [manager] = served
    manager._schedule_thread.join(timeout=5)
    assert ("enable", "--now", "--no-block", "btrfs-remote-backup.timer") in (
        isolated_systemd.systemctl
    )


def test_oneshot_leaves_the_timer_alone(config_path, monkeypatch, isolated_systemd):
    monkeypatch.setattr(daemon_main, "run_oneshot", lambda args, manager: 0)
    assert daemon_main.main(["--oneshot", "-c", config_path()]) == 0
    assert isolated_systemd.systemctl == []
