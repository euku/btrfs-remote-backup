"""End-to-end job flow, with all subprocesses faked.

These tests exercise the stage ordering, strategy selection, rollback and
retention integration without needing root or a btrfs filesystem.
"""

from __future__ import annotations

import itertools
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from btrfs_remote_backup.config import (
    Behaviour,
    Config,
    Destination,
    LocalRetention,
    RetentionPolicy,
    Source,
)
from btrfs_remote_backup.core.btrfs import Btrfs
from btrfs_remote_backup.core.remote import LocalDestination
from btrfs_remote_backup.core.snapshots import format_timestamp
from btrfs_remote_backup.job import BackupJob
from btrfs_remote_backup.state import StateStore

NOW = datetime(2026, 9, 5, 12, 0, 0)
PARENT_TS = format_timestamp(NOW - timedelta(hours=1))
NEW_TS = format_timestamp(NOW)


def make_config(tmp_path: Path, **overrides) -> Config:
    base = dict(
        snapshot_base=tmp_path / "snapshots",
        state_path=tmp_path / "state.db",
        lock_path=tmp_path / "run.lock",
        sources=(Source(subvolume=tmp_path / "live" / "home", name="home"),),
        destination=Destination(type="local", path=tmp_path / "dest"),
        retention=RetentionPolicy(),
        local_retention=LocalRetention(keep_snapshots=2),
        behaviour=Behaviour(allow_full_send="ask"),
    )
    base.update(overrides)
    return Config(**base)


class FakeBtrfs(Btrfs):
    """Btrfs wrapper backed by real directories and a UUID table."""

    def __init__(self, runner, uuids: dict[str, str]):
        super().__init__(runner)
        self.uuids = uuids
        self.received: dict[str, str] = {}
        self.deleted: list[Path] = []
        self.snapshotted: list[tuple[Path, Path]] = []

    def is_subvolume(self, path: Path) -> bool:
        return True

    def show(self, path: Path):
        from btrfs_remote_backup.core.btrfs import SubvolumeInfo

        return SubvolumeInfo(
            path=path,
            uuid=self.uuids[path.name],
            received_uuid=self.received.get(path.name),
            read_only=True,
        )

    def snapshot_readonly(self, source: Path, target: Path) -> None:
        target.mkdir(parents=True)
        self.uuids.setdefault(target.name, f"uuid-{target.name}")
        self.snapshotted.append((source, target))

    def delete(self, path: Path) -> None:
        self.deleted.append(path)
        if path.exists():
            path.rmdir()


class FakeDestination(LocalDestination):
    """In-memory destination: a name -> received_uuid mapping."""

    def __init__(self, config, runner, snapshots: dict[str, str] | None = None):
        super().__init__(config, runner)
        self.snapshots = dict(snapshots or {})
        self.received: list[Path] = []
        self.deleted: list[Path] = []
        self.finalized: list[tuple[Path, Path]] = []
        self.fail_transfer = False
        self.cancel_transfer = False

    def exec(self, argv, *, check=True, mutating=True):
        from btrfs_remote_backup.core.runner import CompletedCommand

        return CompletedCommand(list(argv), 0, "", "")

    def check_reachable(self) -> list[str]:
        return []

    def ensure_dirs(self, source_name: str) -> None:
        return None

    def clean_transfer_dir(self, source_name: str) -> None:
        return None

    def list_snapshot_names(self, source_name: str):
        return sorted(self.snapshots)

    def received_uuid(self, path: Path):
        return self.snapshots.get(path.name)

    def finalize(self, temp_path: Path, final_path: Path) -> None:
        self.finalized.append((temp_path, final_path))
        self.snapshots[final_path.name] = f"uuid-{final_path.name}"

    def delete_snapshot(self, path: Path) -> None:
        self.deleted.append(path)
        self.snapshots.pop(path.name, None)


@pytest.fixture
def env(tmp_path, runner, monkeypatch):
    """A job wired up with fakes; transfer is stubbed to succeed."""
    config = make_config(tmp_path)
    (tmp_path / "live" / "home").mkdir(parents=True)
    (config.snapshot_base / "home").mkdir(parents=True)

    uuids: dict[str, str] = {}
    btrfs = FakeBtrfs(runner, uuids)
    destination = FakeDestination(config.destination, runner)
    state = StateStore(config.state_path)

    pipelines: list[list[list[str]]] = []

    def fake_run_pipeline(stages, _runner, **kwargs):
        from btrfs_remote_backup.core.transfer import TransferResult

        pipelines.append(stages)
        on_progress = kwargs.get("on_progress")
        if on_progress is not None:
            # Simulate one progress sample so the callback is exercised.
            on_progress(1024, 1024.0, 1.0)
        if destination.cancel_transfer:
            from btrfs_remote_backup.errors import BackupCancelled

            # What run_pipeline does after terminating every stage.
            raise BackupCancelled("transfer cancelled by the user")
        if destination.fail_transfer:
            return TransferResult(1, 0, "send exploded", "")
        return TransferResult(0, 0, "", "")

    monkeypatch.setattr("btrfs_remote_backup.job.run_pipeline", fake_run_pipeline)

    def make_job(**kwargs):
        return BackupJob(
            config=kwargs.pop("config", config),
            source=config.sources[0],
            btrfs=btrfs,
            destination=destination,
            state=state,
            timestamp=NOW,
            **kwargs,
        )

    yield type(
        "Env",
        (),
        {
            "config": config,
            "btrfs": btrfs,
            "destination": destination,
            "state": state,
            "uuids": uuids,
            "pipelines": pipelines,
            "make_job": staticmethod(make_job),
            "snapshot_dir": config.snapshot_base / "home",
        },
    )()
    state.close()


def add_local_snapshot(env, name: str, uuid: str) -> None:
    (env.snapshot_dir / name).mkdir(parents=True, exist_ok=True)
    env.uuids[name] = uuid


def test_incremental_send_when_uuids_match(env):
    add_local_snapshot(env, PARENT_TS, "uuid-parent")
    env.destination.snapshots[PARENT_TS] = "uuid-parent"

    result = env.make_job().run()

    assert result.ok
    assert result.strategy == "incremental"
    assert result.parent_name == PARENT_TS
    send_stage = env.pipelines[0][0]
    assert "-p" in send_stage
    assert str(env.snapshot_dir / PARENT_TS) in send_stage


def test_full_send_blocked_by_default(env):
    """The script's `is_full_send_enforced` TODO, now a real policy."""
    result = env.make_job().run()
    assert result.status == "needs-full-send"
    assert "allow_full_send" in (result.message or "")
    assert env.pipelines == []
    # The local snapshot created for the attempt is rolled back.
    assert not (env.snapshot_dir / NEW_TS).exists()


def test_full_send_allowed_by_flag(env):
    result = env.make_job(force_full=True).run()
    assert result.ok
    assert result.strategy == "full"
    assert "-p" not in env.pipelines[0][0]


def test_full_send_allowed_by_config(env, tmp_path):
    config = make_config(tmp_path, behaviour=Behaviour(allow_full_send="always"))
    result = env.make_job(config=config).run()
    assert result.ok
    assert result.strategy == "full"


def test_diverged_uuid_does_not_use_stale_parent(env):
    """Same directory name on both sides, unrelated subvolumes."""
    add_local_snapshot(env, PARENT_TS, "uuid-local")
    env.destination.snapshots[PARENT_TS] = "uuid-remote-different"
    result = env.make_job().run()
    assert result.status == "needs-full-send"
    assert "diverged" in (result.message or "")


def test_snapshot_brought_back_from_the_destination_is_a_parent(env):
    """After a restore the local copy has a new UUID; received_uuid is the link."""
    add_local_snapshot(env, PARENT_TS, "uuid-restored-copy")
    env.btrfs.received[PARENT_TS] = "uuid-before-the-restore"
    env.destination.snapshots[PARENT_TS] = "uuid-before-the-restore"
    result = env.make_job().run()
    assert result.ok
    assert result.strategy == "incremental"
    assert result.parent_name == PARENT_TS


def test_own_uuid_of_a_received_snapshot_is_not_a_match(env):
    """``btrfs send -p`` would name its received_uuid, which the destination lacks."""
    add_local_snapshot(env, PARENT_TS, "uuid-copy")
    env.btrfs.received[PARENT_TS] = "uuid-elsewhere"
    env.destination.snapshots[PARENT_TS] = "uuid-copy"
    result = env.make_job().run()
    assert result.status == "needs-full-send"


def test_new_snapshot_is_announced_by_its_own_uuid(env):
    """An inherited received_uuid must make the receiver refuse, not pass its check."""
    add_local_snapshot(env, NEW_TS, "uuid-new")
    env.btrfs.received[NEW_TS] = "uuid-before-the-restore"
    [snapshot] = env.make_job().local_snapshots()
    assert snapshot.uuid == "uuid-new"


def test_finalize_is_called_with_transfer_and_final_paths(env):
    result = env.make_job(force_full=True).run()
    assert result.ok
    temp, final = env.destination.finalized[0]
    assert temp == env.config.destination.path / "home" / "incoming" / NEW_TS
    assert final == env.config.destination.path / "home" / NEW_TS


def test_failed_transfer_rolls_back_local_snapshot(env):
    env.destination.fail_transfer = True
    result = env.make_job(force_full=True).run()
    assert result.status == "failed"
    assert "send exploded" in (result.message or "")
    assert not (env.snapshot_dir / NEW_TS).exists()
    assert env.destination.finalized == []


def test_cancelled_transfer_rolls_back_and_is_recorded_as_cancelled(env):
    env.destination.cancel_transfer = True
    result = env.make_job(force_full=True).run()
    assert result.status == "cancelled"
    assert not result.ok
    # Rollback: the local snapshot of the attempt is gone, nothing published.
    assert not (env.snapshot_dir / NEW_TS).exists()
    assert env.destination.finalized == []
    assert env.state.recent_runs()[0].status == "cancelled"


def test_cancel_before_start_creates_no_snapshot(env):
    from btrfs_remote_backup.core.transfer import TransferControl

    control = TransferControl()
    control.cancel.set()
    result = env.make_job(force_full=True, control=control).run()
    assert result.status == "cancelled"
    assert env.btrfs.snapshotted == []
    assert env.pipelines == []


def test_failed_run_is_recorded_in_history(env):
    env.destination.fail_transfer = True
    env.make_job(force_full=True).run()
    run = env.state.recent_runs()[0]
    assert run.status == "failed"
    assert run.source == "home"


def test_successful_run_is_recorded(env):
    env.make_job(force_full=True).run()
    run = env.state.recent_runs()[0]
    assert run.status == "success"
    assert run.snapshot == NEW_TS
    assert run.strategy == "full"


def test_run_history_records_the_bytes_sent(env):
    job = env.make_job(force_full=True)
    job.on_progress = lambda *_a: None
    job.run()
    assert env.state.recent_runs()[0].bytes_sent == 1024


def test_failed_run_records_the_bytes_sent_before_the_failure(env):
    env.destination.fail_transfer = True
    job = env.make_job(force_full=True)
    job.on_progress = lambda *_a: None
    job.run()
    run = env.state.recent_runs()[0]
    assert run.status == "failed"
    assert run.bytes_sent == 1024


def test_run_history_records_the_real_start_of_each_source(env, monkeypatch):
    # The shared run timestamp names the snapshot; the history must not use
    # it, or every later source of a run would include the earlier ones.
    later = NOW + timedelta(minutes=30)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return later

    monkeypatch.setattr("btrfs_remote_backup.job.datetime", Clock)
    env.make_job(force_full=True).run()
    run = env.state.recent_runs()[0]
    assert run.started == later
    assert run.snapshot == NEW_TS


def test_run_without_byte_counter_records_unknown_size(env):
    env.make_job(force_full=True).run()
    assert env.state.recent_runs()[0].bytes_sent is None


def test_local_parents_are_pruned_to_configured_count(env):
    for hours in range(2, 8):
        name = format_timestamp(NOW - timedelta(hours=hours))
        add_local_snapshot(env, name, f"uuid-{name}")
    add_local_snapshot(env, PARENT_TS, "uuid-parent")
    env.destination.snapshots[PARENT_TS] = "uuid-parent"

    result = env.make_job().run()

    assert result.ok
    remaining = sorted(p.name for p in env.snapshot_dir.iterdir())
    assert len(remaining) == 2
    assert NEW_TS in remaining


def test_remote_snapshot_outside_all_tiers_is_pruned(env, tmp_path):
    config = make_config(
        tmp_path,
        retention=RetentionPolicy(
            keep_all_hours=24, keep_hourly=0, keep_daily=0,
            keep_weekly=0, keep_monthly=0, keep_yearly=0,
        ),
    )
    old = format_timestamp(NOW - timedelta(days=900))
    env.destination.snapshots[old] = f"uuid-{old}"
    result = env.make_job(config=config, force_full=True).run()
    assert result.ok
    # The snapshot just made is protected, the ancient one is gone.
    assert NEW_TS in env.destination.snapshots
    assert old not in env.destination.snapshots
    assert old in result.pruned_remote


def test_new_snapshot_is_protected_even_under_zero_retention(env, tmp_path):
    config = make_config(
        tmp_path,
        retention=RetentionPolicy(
            keep_all_hours=0, keep_hourly=0, keep_daily=0,
            keep_weekly=0, keep_monthly=0, keep_yearly=0,
        ),
    )
    result = env.make_job(config=config, force_full=True).run()
    assert result.ok
    assert NEW_TS in env.destination.snapshots


def test_progress_callback_receives_stages(env):
    seen: list[str] = []
    job = env.make_job(force_full=True)

    def _cb(stage, message, *_args):
        seen.append(stage)

    job.on_progress = _cb
    job.run()
    assert "preflight" in seen
    assert "snapshot" in seen
    assert "transfer" in seen
    assert "finalize" in seen
    assert seen[-1] == "done"



class StepMeter:
    """A disk that has written 10 MiB more at every read."""

    def __init__(self) -> None:
        self.value = 0

    def written(self) -> int:
        self.value += 10 * 1024 * 1024
        return self.value


def test_transfer_message_shows_the_disk_write_rate(env, monkeypatch):
    clock = itertools.count(100.0, 1.0)
    monkeypatch.setattr("btrfs_remote_backup.job.time.monotonic", lambda: next(clock))
    messages: list[str] = []
    job = env.make_job(force_full=True, write_meter=StepMeter())
    job.on_progress = lambda stage, message, *_a: messages.append(message)
    job.run()
    assert "full: 1.0 KB sent, writing 10.0 MB/s to disk, 0:01 elapsed" in messages


def test_transfer_message_without_meter_shows_the_stream_rate(env):
    messages: list[str] = []
    job = env.make_job(force_full=True)
    job.on_progress = lambda stage, message, *_a: messages.append(message)
    job.run()
    assert "full: 1.0 KB sent, 1.0 KB/s, 0:01 elapsed" in messages

def test_missing_source_fails_cleanly(env, tmp_path):
    config = make_config(
        tmp_path, sources=(Source(subvolume=tmp_path / "nope", name="home"),)
    )
    job = env.make_job(config=config)
    job.source = config.sources[0]
    result = job.run()
    assert result.status == "failed"
    assert "does not exist" in (result.message or "")


def test_transfer_reports_the_send_size_estimate(env, monkeypatch):
    from btrfs_remote_backup.core.estimate import SendSizeEstimate

    def start_now(self):
        self.pending = False
        self.total = 123456
        return self

    monkeypatch.setattr(SendSizeEstimate, "start", start_now)
    add_local_snapshot(env, PARENT_TS, "uuid-parent")
    env.destination.snapshots[PARENT_TS] = "uuid-parent"
    events: list[tuple] = []
    job = env.make_job()
    job.on_progress = lambda *args: events.append(args)
    assert job.run().ok
    transfer = [e for e in events if e[0] == "transfer" and len(e) == 7]
    assert transfer and transfer[0][6] == "123456"


def test_estimate_uses_the_same_parent_as_the_send(env, monkeypatch):
    from btrfs_remote_backup.core.estimate import SendSizeEstimate

    argvs: list[list[str]] = []
    monkeypatch.setattr(SendSizeEstimate, "start", lambda self: argvs.append(self.argv) or self)
    add_local_snapshot(env, PARENT_TS, "uuid-parent")
    env.destination.snapshots[PARENT_TS] = "uuid-parent"
    job = env.make_job()
    job.on_progress = lambda *_a: None
    assert job.run().ok
    send = env.pipelines[0][0]
    assert argvs == [[*send[:2], "--no-data", *send[2:]]]


def test_failing_estimate_does_not_fail_the_backup(env):
    # FakeRunner.popen raises FileNotFoundError: btrfs is "not installed".
    events: list[tuple] = []
    job = env.make_job(force_full=True)
    job.on_progress = lambda *args: events.append(args)
    assert job.run().ok
    assert env.btrfs.runner.called_with("btrfs send --no-data")


def test_no_estimate_without_a_progress_listener(env):
    assert env.make_job(force_full=True).run().ok
    assert not env.btrfs.runner.called_with("--no-data")


def test_retention_policy_is_sent_in_the_preflight_but_not_in_a_dry_run(env, monkeypatch):
    # The policy reaches the destination before the first stream (a remote
    # destination applies it itself); a dry run must not rewrite it.
    sent: list[object] = []
    monkeypatch.setattr(env.destination, "set_retention", sent.append, raising=False)
    env.make_job(dry_run=True).preflight()
    assert sent == []
    env.make_job().preflight()
    assert sent == [env.config.retention]
