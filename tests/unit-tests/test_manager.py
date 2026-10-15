"""Job manager: serialisation, state transitions, pause and cancel."""

from __future__ import annotations

from dataclasses import replace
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


def test_unreachable_destination_fails_the_run_instead_of_escaping(manager, monkeypatch):
    # Regression (system test S2 test_changed_host_key_stops_backup): the
    # retention policy was sent before the jobs ran, so an SSH failure (a
    # changed host key) escaped the manager: no history entry, and the daemon
    # stayed "running".  It must fail the run, before any snapshot is taken.
    from btrfs_remote_backup.core.btrfs import Btrfs
    from btrfs_remote_backup.core.remote import LocalDestination
    from btrfs_remote_backup.errors import RemoteError

    def unreachable(self, policy):
        raise RemoteError("Host key verification failed.")

    monkeypatch.setattr(Btrfs, "is_subvolume", lambda self, path: True)
    monkeypatch.setattr(LocalDestination, "check_reachable", lambda self: [])
    monkeypatch.setattr(LocalDestination, "set_retention", unreachable)
    [result] = manager.run_sync()
    assert result.status == "failed"
    assert "Host key verification failed." in result.message
    assert manager.status.state == DaemonState.ERROR
    assert not manager.is_running
    assert not (manager.config.snapshot_base / "home").exists()


def test_failed_command_summary_keeps_its_cause(manager, monkeypatch):
    # Regression: the status showed only "command failed (1): mkdir -p ..." and
    # dropped mkdir's "Read-only file system" from the next line.
    monkeypatch.setattr(
        "btrfs_remote_backup.daemon.manager.BackupJob.run",
        lambda self: JobResult(
            source=self.source.name,
            status="failed",
            message="command failed (1): mkdir -p /media/x\nmkdir: /media/x: Read-only file system",
        ),
    )
    manager.run_sync()
    assert manager.status.last_error == (
        "home: command failed (1): mkdir -p /media/x: mkdir: /media/x: Read-only file system"
    )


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


def test_status_carries_the_send_size_estimate(manager, monkeypatch):
    seen: list[dict[str, str]] = []
    manager.add_listener(lambda status: seen.append(status.as_dict()))

    def fake_run(self):
        self.on_progress("transfer", "sending", 10, 1.0, 1.0, 40, "1000")
        return JobResult(source=self.source.name, status="success")

    monkeypatch.setattr("btrfs_remote_backup.daemon.manager.BackupJob.run", fake_run)
    manager.run_sync()
    sample = next(d for d in seen if d["stage"] == "transfer")
    assert (sample["stream_bytes"], sample["stream_total"]) == ("40", "1000")
    # Cleared with the rest of the progress once the run is over.
    assert manager.status.as_dict()["stream_total"] == ""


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



class CountingMeter:
    """Stands in for core.diskio.WriteMeter."""

    def __init__(self) -> None:
        self.value = 0

    def written(self) -> int:
        return self.value


def test_disk_written_is_empty_without_a_meter(manager):
    assert manager.status.as_dict()["disk_written"] == ""


def test_disk_written_is_read_live_during_the_run_and_dropped_after(manager, monkeypatch):
    meter = CountingMeter()
    monkeypatch.setattr(
        "btrfs_remote_backup.core.remote.LocalDestination.write_meter", lambda _self: meter
    )
    seen: dict[str, object] = {}

    def fake_run(self):
        seen["job_meter"] = self.write_meter
        meter.value = 1000
        seen["first"] = manager.status.as_dict()["disk_written"]
        # The disk keeps writing after the last progress event (finalize).
        meter.value = 5000
        seen["later"] = manager.status.as_dict()["disk_written"]
        return JobResult(source=self.source.name, status="success")

    monkeypatch.setattr("btrfs_remote_backup.daemon.manager.BackupJob.run", fake_run)
    manager.run_sync()
    assert seen == {"job_meter": meter, "first": "1000", "later": "5000"}
    assert manager.status.write_meter is None
    assert manager.status.as_dict()["disk_written"] == ""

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


def test_destination_check_reports_reachable(manager, monkeypatch):
    # The check runs inside the daemon unit, whose sandbox statvfs sees.
    monkeypatch.setenv("BTRFS_REMOTE_BACKUP_DAEMON", "1")
    manager.config.destination.path.mkdir(parents=True)
    manager._check_destination()
    assert manager.status.destination_check == "reachable"
    assert manager.status.destination_error == ""


def test_outdated_destination_check_does_not_overwrite_newer_one(manager, monkeypatch):
    # A slow check of the old (ssh) destination must not replace the result
    # of the check started after the destination was changed.
    import threading

    release_old = threading.Event()
    calls: list[str] = []

    class FakeDestination:
        def __init__(self, name):
            self.name = name

        def check_reachable(self):
            calls.append(self.name)
            if self.name == "old":
                release_old.wait(timeout=5)
                raise RuntimeError("destination request failed: ssh://old")
            return []

    names = iter(["old", "new"])
    monkeypatch.setattr(
        "btrfs_remote_backup.daemon.manager.make_destination",
        lambda config, runner, **_kwargs: FakeDestination(next(names)),
    )
    threads: list[threading.Thread] = []
    real_thread = threading.Thread

    def recording_thread(*args, **kwargs):
        thread = real_thread(*args, **kwargs)
        threads.append(thread)
        return thread

    monkeypatch.setattr("btrfs_remote_backup.daemon.manager.threading.Thread", recording_thread)

    manager.start_destination_check()  # old: blocks
    while calls != ["old"]:
        threads[0].join(timeout=0.01)
    manager.start_destination_check()  # new: finishes at once
    threads[1].join(timeout=5)
    assert manager.status.destination_check == "reachable"

    release_old.set()
    threads[0].join(timeout=5)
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


# ---- configuration reload -------------------------------------------------


def _write_config(config: Config, path) -> None:
    from btrfs_remote_backup.core.setup import config_to_dict, save_config_toml

    save_config_toml(config_to_dict(config), path)


def _with_destination(config: Config, path) -> Config:
    return replace(config, destination=Destination(type="local", path=path))


@pytest.fixture
def file_manager(config, tmp_path) -> JobManager:
    path = tmp_path / "config.toml"
    _write_config(config, path)
    return JobManager(config, clock=lambda: NOW, config_path=path)


def test_unchanged_config_file_is_not_reloaded(file_manager):
    before = file_manager.config
    assert file_manager.reload_config_if_changed() is False
    assert file_manager.config is before


def test_edited_config_file_is_adopted_and_destination_rechecked(file_manager, tmp_path):
    # Regression: switching the destination (e.g. ssh -> local) left the
    # daemon checking, and backing up to, the destination it started with.
    seen: list[str] = []
    file_manager._destination_check_enabled = True
    file_manager.start_destination_check = lambda: seen.append("check")
    file_manager.status.destination_check = "failed"
    file_manager.status.destination_error = "destination request failed: old"

    new_dest = tmp_path / "other-dest"
    _write_config(_with_destination(file_manager.config, new_dest), file_manager.config_path)

    assert file_manager.reload_config_if_changed() is True
    assert file_manager.config.destination.path == new_dest
    assert file_manager.status.destination_error == ""
    assert seen == ["check"]
    assert file_manager.reload_config_if_changed() is False  # only once


def test_reload_without_destination_change_does_not_recheck(file_manager):
    seen: list[str] = []
    file_manager._destination_check_enabled = True
    file_manager.start_destination_check = lambda: seen.append("check")
    changed = replace(file_manager.config, retention=RetentionPolicy(keep_daily=3))
    _write_config(changed, file_manager.config_path)

    assert file_manager.reload_config_if_changed() is True
    assert file_manager.config.retention.keep_daily == 3
    assert seen == []


def test_broken_config_file_keeps_the_loaded_config(file_manager):
    before = file_manager.config
    file_manager.config_path.write_text("this is = = not toml", encoding="utf-8")
    assert file_manager.reload_config_if_changed() is False
    assert file_manager.config is before


def test_config_is_not_reloaded_during_a_run(file_manager, tmp_path):
    before = file_manager.config
    _write_config(_with_destination(before, tmp_path / "x"), file_manager.config_path)
    file_manager._active.set()
    try:
        assert file_manager.reload_config_if_changed() is False
    finally:
        file_manager._active.clear()
    assert file_manager.config is before
    assert file_manager.reload_config_if_changed() is True  # picked up afterwards


def test_own_config_save_is_not_reloaded(file_manager):
    updated = replace(file_manager.config, retention=RetentionPolicy(keep_daily=5))
    file_manager.update_config(updated)
    assert file_manager.reload_config_if_changed() is False
    assert file_manager.config is updated


def test_start_uses_the_edited_destination(file_manager, tmp_path, monkeypatch):
    used: list[object] = []

    def fake_run(self):
        used.append(self.config.destination.path)
        return JobResult(source=self.source.name, status="success")

    monkeypatch.setattr("btrfs_remote_backup.daemon.manager.BackupJob.run", fake_run)
    new_dest = tmp_path / "new-dest"
    new_dest.mkdir()
    _write_config(_with_destination(file_manager.config, new_dest), file_manager.config_path)

    assert file_manager.start(["home"])
    file_manager._thread.join(timeout=5)
    assert used == [new_dest]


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


# ---- before setup ---------------------------------------------------------


@pytest.fixture
def unconfigured(tmp_path) -> JobManager:
    return JobManager.unconfigured(tmp_path / "config.toml", clock=lambda: NOW)


def test_unconfigured_manager_reports_setup_required(unconfigured):
    assert unconfigured.status.state == DaemonState.SETUP_REQUIRED
    assert unconfigured.status.as_dict()["state"] == "setup-required"
    assert unconfigured.configured is False
    assert unconfigured.reload_config_if_changed() is False


def test_unconfigured_manager_refuses_to_run(unconfigured, monkeypatch):
    from btrfs_remote_backup.errors import ConfigError

    def no_job(self):  # pragma: no cover - must not be reached
        raise AssertionError("a job ran against the placeholder configuration")

    monkeypatch.setattr("btrfs_remote_backup.daemon.manager.BackupJob.run", no_job)
    with pytest.raises(ConfigError, match="no configuration file"):
        unconfigured.start([])
    assert not unconfigured.is_running
    assert unconfigured.status.state == DaemonState.SETUP_REQUIRED


def test_unconfigured_manager_adopts_the_first_config(unconfigured, config):
    seen: list[str] = []
    published: list[DaemonState] = []
    unconfigured.start_destination_check = lambda: seen.append("check")
    unconfigured.add_listener(lambda status: published.append(status.state))

    _write_config(config, unconfigured.config_path)

    assert unconfigured.reload_config_if_changed() is True
    assert unconfigured.configured is True
    assert unconfigured.config.sources[0].name == "home"
    assert unconfigured.status.state == DaemonState.IDLE
    # The new destination is checked even though no check ran before.
    assert seen == ["check"]
    assert published[-1] == DaemonState.IDLE
    assert unconfigured.reload_config_if_changed() is False


def test_unconfigured_manager_can_start_once_the_config_appears(
    unconfigured, config, monkeypatch
):
    monkeypatch.setattr(
        "btrfs_remote_backup.daemon.manager.BackupJob.run",
        lambda self: JobResult(source=self.source.name, status="success"),
    )
    unconfigured.start_destination_check = lambda: None
    _write_config(config, unconfigured.config_path)

    assert unconfigured.start(["home"])
    unconfigured._thread.join(timeout=5)
    assert unconfigured.status.state == DaemonState.IDLE
    assert unconfigured.status.last_success == NOW


def test_broken_first_config_keeps_setup_required(unconfigured):
    unconfigured.config_path.write_text("this is = = not toml", encoding="utf-8")
    assert unconfigured.reload_config_if_changed() is False
    assert unconfigured.configured is False
    assert unconfigured.status.state == DaemonState.SETUP_REQUIRED


# ---- schedule ------------------------------------------------------------------


def test_apply_schedule_enables_the_timer(manager, isolated_systemd):
    assert manager.apply_schedule() == ""
    assert isolated_systemd.systemctl[-1][:2] == ("enable", "--now")
    assert manager.status.schedule_error == ""


def test_apply_schedule_publishes_a_failure(manager, monkeypatch):
    published: list[str] = []
    manager.add_listener(lambda status: published.append(status.schedule_error))
    monkeypatch.setattr(
        "btrfs_remote_backup.daemon.scheduler.sync_timer", lambda schedule: "boom"
    )
    assert manager.apply_schedule() == "boom"
    assert published == ["boom"]
    assert manager.status.as_dict()["schedule_error"] == "boom"


def test_apply_schedule_survives_an_unexpected_error(manager, monkeypatch):
    def explode(schedule):
        raise PermissionError("denied")

    monkeypatch.setattr("btrfs_remote_backup.daemon.scheduler.sync_timer", explode)
    assert manager.apply_schedule() == "PermissionError: denied"


def test_placeholder_config_never_touches_the_timer(unconfigured, isolated_systemd):
    """``Config()`` defaults to hourly; setup has not chosen anything yet."""
    assert unconfigured.apply_schedule() == ""
    unconfigured.start_schedule_sync()
    assert isolated_systemd.systemctl == []


def test_first_config_enables_the_timer(unconfigured, config, isolated_systemd):
    # Regression: after setup the timer stayed disabled, so no automatic
    # backup ever ran.
    unconfigured.start_destination_check = lambda: None
    _write_config(config, unconfigured.config_path)

    assert unconfigured.reload_config_if_changed() is True
    unconfigured._schedule_thread.join(timeout=5)
    assert ("enable", "--now", "--no-block", "btrfs-remote-backup.timer") in (
        isolated_systemd.systemctl
    )


def test_schedule_edited_in_the_file_is_applied(file_manager, isolated_systemd):
    from btrfs_remote_backup.config import Schedule

    _write_config(replace(file_manager.config, schedule=Schedule(mode="manual")),
                  file_manager.config_path)
    assert file_manager.reload_config_if_changed() is True
    file_manager._schedule_thread.join(timeout=5)
    assert isolated_systemd.systemctl[-1][0] == "disable"


def test_reload_without_schedule_change_leaves_the_timer_alone(file_manager, isolated_systemd):
    changed = replace(file_manager.config, retention=RetentionPolicy(keep_daily=3))
    _write_config(changed, file_manager.config_path)
    assert file_manager.reload_config_if_changed() is True
    assert file_manager._schedule_thread is None
    assert isolated_systemd.systemctl == []


# ---- destination space ------------------------------------------------------


def test_status_reports_space_cached_by_any_process(manager):
    from btrfs_remote_backup.core.remote import describe_destination
    from btrfs_remote_backup.core.space import DestinationSpace, save_space

    assert manager.status.as_dict()["space_size"] == ""
    # E.g. the CLI's `check` wrote the cache; the next poll picks it up.
    save_space(
        manager.space_cache,
        describe_destination(manager.config.destination),
        DestinationSpace(1000, 400, 600, NOW),
    )
    manager.refresh_space()
    status = manager.status.as_dict()
    assert (status["space_size"], status["space_used"], status["space_avail"]) == (
        "1000", "400", "600",
    )
    assert status["space_checked"] == NOW.isoformat()

    # A new destination does not inherit the figures of the old one.
    manager.config = _with_destination(manager.config, manager.config.destination.path / "new")
    manager.refresh_space()
    assert manager.status.as_dict()["space_avail"] == ""


def test_space_reported_during_a_run_is_published_when_it_finishes(manager, monkeypatch):
    from btrfs_remote_backup.core.space import DestinationSpace

    def fake_run(self):
        self.destination._record_space(DestinationSpace(10, 4, 6, NOW))
        return JobResult(source=self.source.name, status="success")

    monkeypatch.setattr("btrfs_remote_backup.daemon.manager.BackupJob.run", fake_run)
    published: list[str] = []
    manager.add_listener(lambda status: published.append(status.as_dict()["space_avail"]))
    manager.run_sync()
    assert published[-1] == "6"
