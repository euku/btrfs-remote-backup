from datetime import datetime, timedelta
from pathlib import Path

from btrfs_remote_backup.core.snapshots import Snapshot, format_timestamp
from btrfs_remote_backup.state import StateStore

NOW = datetime(2026, 9, 5, 12, 0, 0)


def snap(moment, uuid="uuid-1", location="remote"):
    name = format_timestamp(moment)
    return Snapshot("home", name, moment, Path(f"/d/home/{name}"), uuid, location)


def test_creates_schema(tmp_path):
    store = StateStore(tmp_path / "sub" / "state.db")
    assert (tmp_path / "sub" / "state.db").exists()
    row = store.conn.execute(
        "SELECT value FROM meta WHERE key = 'schema_version'"
    ).fetchone()
    assert row["value"] == "1"
    store.close()


def test_record_and_list_snapshot(tmp_path):
    with StateStore(tmp_path / "state.db") as store:
        store.record_snapshot(snap(NOW))
        rows = store.list_snapshots("home", "remote")
        assert len(rows) == 1
        assert rows[0].uuid == "uuid-1"


def test_record_is_idempotent_and_updates_uuid(tmp_path):
    with StateStore(tmp_path / "state.db") as store:
        store.record_snapshot(snap(NOW, uuid=None))
        store.record_snapshot(snap(NOW, uuid="uuid-late"))
        rows = store.list_snapshots("home", "remote")
        assert len(rows) == 1
        assert rows[0].uuid == "uuid-late"


def test_sync_replaces_inventory(tmp_path):
    with StateStore(tmp_path / "state.db") as store:
        store.record_snapshot(snap(NOW - timedelta(days=1)))
        store.sync_snapshots("home", "remote", [snap(NOW)])
        rows = store.list_snapshots("home", "remote")
        assert [r.name for r in rows] == [format_timestamp(NOW)]


def test_locations_are_independent(tmp_path):
    with StateStore(tmp_path / "state.db") as store:
        store.record_snapshot(snap(NOW, location="local"))
        store.record_snapshot(snap(NOW, location="remote"))
        assert len(store.list_snapshots("home", "local")) == 1
        assert len(store.list_snapshots("home", "remote")) == 1


def test_forget_snapshot(tmp_path):
    with StateStore(tmp_path / "state.db") as store:
        s = snap(NOW)
        store.record_snapshot(s)
        store.forget_snapshot("home", s.name, "remote")
        assert store.list_snapshots("home", "remote") == []


def test_run_lifecycle(tmp_path):
    with StateStore(tmp_path / "state.db") as store:
        run_id = store.start_run("home", NOW)
        assert store.recent_runs()[0].status == "running"
        store.finish_run(
            run_id,
            status="success",
            finished=NOW + timedelta(minutes=3),
            strategy="incremental",
            parent_name="2026-09-05_10-00-00",
            snapshot=format_timestamp(NOW),
        )
        run = store.recent_runs()[0]
        assert run.status == "success"
        assert run.strategy == "incremental"
        assert run.finished is not None


def test_recent_runs_ordering_and_filter(tmp_path):
    with StateStore(tmp_path / "state.db") as store:
        store.start_run("root", NOW - timedelta(hours=2))
        store.start_run("home", NOW)
        runs = store.recent_runs()
        assert runs[0].source == "home"
        assert [r.source for r in store.recent_runs(source="root")] == ["root"]


def test_last_successful_run(tmp_path):
    with StateStore(tmp_path / "state.db") as store:
        failed = store.start_run("home", NOW - timedelta(hours=1))
        store.finish_run(failed, status="failed", finished=NOW, message="boom")
        assert store.last_successful_run() is None
        ok = store.start_run("home", NOW)
        store.finish_run(ok, status="success", finished=NOW)
        assert store.last_successful_run().id == ok
