"""Job manager: serialisation, state transitions, pause and cancel."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from btrfs_remote_backup.config import (
    Behaviour,
    Config,
    Destination,
    LocalRetention,
    RetentionPolicy,
    Source,
)
from btrfs_remote_backup.daemon.manager import DaemonState, JobManager, Status
from btrfs_remote_backup.job import JobResult

NOW = datetime(2026, 9, 5, 12, 0, 0)


@pytest.fixture
def config(tmp_path) -> Config:
    (tmp_path / "live" / "home").mkdir(parents=True)
    return Config(
        snapshot_base=tmp_path / "snaps",
        state_path=tmp_path / "state.db",
        lock_path=tmp_path / "run.lock",
        sources=(
            Source(subvolume=tmp_path / "live" / "home", name="home"),
            Source(subvolume=tmp_path / "live" / "srv", name="srv", enabled=False),
        ),
        destination=Destination(type="local", path=tmp_path / "dest"),
        retention=RetentionPolicy(),
        local_retention=LocalRetention(),
        behaviour=Behaviour(),
    )


@pytest.fixture
def manager(config) -> JobManager:
    return JobManager(config, clock=lambda: NOW)


def test_starts_idle(manager):
    assert manager.status.state == DaemonState.IDLE
    assert not manager.is_running


def test_listeners_receive_status(manager):
    seen: list[DaemonState] = []
    manager.add_listener(lambda status: seen.append(status.state))
    manager._set_state(DaemonState.RUNNING)
    assert seen == [DaemonState.RUNNING]


def test_broken_listener_does_not_break_publishing(manager):
    seen: list[str] = []

    def bad(_status: Status) -> None:
        raise RuntimeError("listener exploded")

    manager.add_listener(bad)
    manager.add_listener(lambda status: seen.append(status.state.value))
    manager._set_state(DaemonState.RUNNING)
    assert seen == ["running"]


def test_pause_and_resume(manager):
    manager.pause(None)
    assert manager.status.state == DaemonState.PAUSED
    assert manager.is_paused
    manager.resume()
    assert manager.status.state == DaemonState.IDLE
    assert not manager.is_paused


def test_timed_pause_expires(config):
    clock = {"now": NOW}
    manager = JobManager(config, clock=lambda: clock["now"])
    manager.pause(NOW + timedelta(minutes=60))
    assert manager.is_paused

    clock["now"] = NOW + timedelta(minutes=61)
    manager.clear_expired_pause()
    assert not manager.is_paused
    assert manager.status.state == DaemonState.IDLE


def test_successful_run_sets_idle_and_last_success(manager, monkeypatch):
    monkeypatch.setattr(
        "btrfs_remote_backup.daemon.manager.BackupJob.run",
        lambda self: JobResult(source=self.source.name, status="success"),
    )
    results = manager.run_sync()
    assert [r.source for r in results] == ["home"]
    assert manager.status.state == DaemonState.IDLE
    assert manager.status.last_success == NOW


def test_failed_run_sets_error(manager, monkeypatch):
    monkeypatch.setattr(
        "btrfs_remote_backup.daemon.manager.BackupJob.run",
        lambda self: JobResult(
            source=self.source.name, status="failed", message="disk on fire"
        ),
    )
    manager.run_sync()
    assert manager.status.state == DaemonState.ERROR
    assert "disk on fire" in manager.status.last_error


def test_needs_full_send_is_attention_not_error(manager, monkeypatch):
    monkeypatch.setattr(
        "btrfs_remote_backup.daemon.manager.BackupJob.run",
        lambda self: JobResult(
            source=self.source.name, status="needs-full-send", message="needs a full send"
        ),
    )
    manager.run_sync()
    assert manager.status.state == DaemonState.NEEDS_ATTENTION


def test_only_enabled_sources_run(manager, monkeypatch):
    ran: list[str] = []

    def fake_run(self):
        ran.append(self.source.name)
        return JobResult(source=self.source.name, status="success")

    monkeypatch.setattr("btrfs_remote_backup.daemon.manager.BackupJob.run", fake_run)
    manager.run_sync()
    assert ran == ["home"]


def test_explicit_source_selection(manager, monkeypatch):
    ran: list[str] = []

    def fake_run(self):
        ran.append(self.source.name)
        return JobResult(source=self.source.name, status="success")

    monkeypatch.setattr("btrfs_remote_backup.daemon.manager.BackupJob.run", fake_run)
    manager.run_sync(["srv"])
    assert ran == ["srv"]


def test_progress_is_published(manager, monkeypatch):
    seen: list[tuple[str, str]] = []
    manager.add_listener(
        lambda status: seen.append((status.progress.stage, status.progress.message))
        if status.progress.stage
        else None
    )

    def fake_run(self):
        self.on_progress("transfer", "sending data", 0, 0.0, 0.0)
        return JobResult(source=self.source.name, status="success")

    monkeypatch.setattr("btrfs_remote_backup.daemon.manager.BackupJob.run", fake_run)
    manager.run_sync()
    assert ("transfer", "sending data") in seen


def test_cancel_stops_before_next_source(config, monkeypatch):
    config = Config(
        **{
            **config.__dict__,
            "sources": (
                Source(subvolume=config.sources[0].subvolume, name="a"),
                Source(subvolume=config.sources[0].subvolume, name="b"),
            ),
        }
    )
    manager = JobManager(config, clock=lambda: NOW)
    ran: list[str] = []

    def fake_run(self):
        ran.append(self.source.name)
        manager.cancel()  # cancel arrives while the first source is running
        return JobResult(source=self.source.name, status="success")

    monkeypatch.setattr("btrfs_remote_backup.daemon.manager.BackupJob.run", fake_run)
    manager._run([], False)
    assert ran == ["a"]


def test_cancel_when_idle_returns_false(manager):
    assert manager.cancel() is False


def test_second_start_is_rejected_while_running(manager, monkeypatch):
    import threading

    release = threading.Event()

    def fake_run(self):
        release.wait(timeout=5)
        return JobResult(source=self.source.name, status="success")

    monkeypatch.setattr("btrfs_remote_backup.daemon.manager.BackupJob.run", fake_run)
    assert manager.start() is True
    try:
        assert manager.start() is False
    finally:
        release.set()


def test_lock_conflict_reports_error(manager, monkeypatch):
    from btrfs_remote_backup.core.lock import RunLock

    other = RunLock(manager.config.lock_path)
    other.acquire()
    try:
        manager.run_sync()
        assert manager.status.state == DaemonState.ERROR
        assert "already in progress" in manager.status.last_error
    finally:
        other.release()


def test_staleness_warning(config):
    clock = {"now": NOW}
    manager = JobManager(config, clock=lambda: clock["now"])
    assert manager.staleness_warning() is True
    manager.status.last_success = NOW
    assert manager.staleness_warning() is False
    clock["now"] = NOW + timedelta(hours=72)
    assert manager.staleness_warning() is True


def test_status_as_dict_is_all_strings(manager):
    manager.status.last_success = NOW
    data = manager.status.as_dict()
    assert all(isinstance(v, str) for v in data.values())
    assert data["state"] == "idle"


# ---- ever_ran: distinguishing "never ran" from "failed" --------------------


def test_ever_ran_false_on_fresh_install(manager):
    assert manager.status.ever_ran is False
    assert manager.status.as_dict()["ever_ran"] == "false"


def test_ever_ran_loaded_from_existing_history(config):
    from btrfs_remote_backup.state import StateStore

    with StateStore(config.state_path) as state:
        run_id = state.start_run("home", NOW)
        state.finish_run(run_id, status="failed", finished=NOW, message="boom")

    manager = JobManager(config, clock=lambda: NOW)
    assert manager.status.ever_ran is True
    assert manager.status.as_dict()["ever_ran"] == "true"


def test_ever_ran_set_after_a_run(manager, monkeypatch):
    monkeypatch.setattr(
        "btrfs_remote_backup.daemon.manager.BackupJob.run",
        lambda self: JobResult(source=self.source.name, status="success"),
    )
    results = manager.run_sync(["home"])
    assert results  # a run happened (ok or failed, doesn't matter)
    assert manager.status.ever_ran is True


# ---- destination health check ----------------------------------------------


def test_destination_check_reports_failure(manager):
    # The fixture's local destination path does not exist.
    manager._check_destination()
    assert manager.status.destination_check == "failed"
    assert "does not exist" in manager.status.destination_error
    assert manager.status.as_dict()["destination_check"] == "failed"


def test_destination_check_reports_reachable(manager):
    manager.config.destination.path.mkdir(parents=True)
    manager._check_destination()
    assert manager.status.destination_check == "reachable"
    assert manager.status.destination_error == ""


def test_finish_rechecks_destination_only_when_enabled(manager):
    seen: list[str] = []
    manager.start_destination_check = lambda: seen.append("check")
    results = [JobResult(source="home", status="success")]

    manager._finish(results)  # check never started -> no recheck
    assert seen == []

    manager._destination_check_enabled = True
    manager._finish(results)
    assert seen == ["check"]


def test_cancel_reaches_the_running_job(config, monkeypatch):
    manager = JobManager(config, clock=lambda: NOW)
    seen: list[bool] = []

    def fake_run(self):
        manager.cancel()
        seen.append(self.control is not None and self.control.cancelled)
        return JobResult(source=self.source.name, status="cancelled", message="cancelled")

    monkeypatch.setattr("btrfs_remote_backup.daemon.manager.BackupJob.run", fake_run)
    manager.run_sync()
    assert seen == [True]
    # Cancelling is the user's choice, not a failure.
    assert manager.status.state == DaemonState.IDLE
    assert manager.status.last_error == ""


def test_new_run_starts_with_a_fresh_control(manager, monkeypatch):
    manager._control.cancel.set()
    ran: list[str] = []
    monkeypatch.setattr(
        "btrfs_remote_backup.daemon.manager.BackupJob.run",
        lambda self: ran.append(self.source.name) or JobResult(self.source.name, "success"),
    )
    manager.run_sync()
    assert ran == ["home"]


def test_transfer_pause_is_cleared_when_the_run_ends(manager, monkeypatch):
    def fake_run(self):
        assert manager.pause_transfer() is True
        assert manager.status.as_dict()["transfer_paused"] == "true"
        return JobResult(self.source.name, "success")

    monkeypatch.setattr("btrfs_remote_backup.daemon.manager.BackupJob.run", fake_run)
    manager.run_sync()
    assert manager.status.transfer_paused is False
    assert manager.pause_transfer() is False  # idle again


def test_runs_left_running_by_a_crash_are_marked_interrupted(manager, config):
    from btrfs_remote_backup.state import StateStore

    with StateStore(config.state_path) as state:
        state.start_run("home", NOW - timedelta(hours=1))
    manager.interrupt_stale_runs()
    with StateStore(config.state_path) as state:
        (run,) = state.recent_runs()
    assert run.status == "interrupted"
    assert run.finished == NOW


def test_stale_runs_are_left_alone_while_another_process_holds_the_lock(manager, config):
    from btrfs_remote_backup.core.lock import RunLock
    from btrfs_remote_backup.state import StateStore

    with StateStore(config.state_path) as state:
        state.start_run("home", NOW)
    with RunLock(config.lock_path):
        manager.interrupt_stale_runs()
    with StateStore(config.state_path) as state:
        assert state.recent_runs()[0].status == "running"
