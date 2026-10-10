"""Daemon API behaviour, exercised without a bus.

The D-Bus layer is a thin shell over :class:`BackupApi` (dbus-fast replaces
decorated method bodies, so they cannot be called in-process). These tests
cover the API: authorisation, delegation and marshalling.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from btrfs_remote_backup.config import (
    Behaviour,
    Config,
    Destination,
    LocalRetention,
    RetentionPolicy,
    Schedule,
    Source,
)
from btrfs_remote_backup.daemon.api import BackupApi
from btrfs_remote_backup.daemon.authz import (
    ACTION_BACKUP,
    ACTION_CONFIGURE,
    ACTION_RESTORE,
    NotAuthorized,
    PolkitAuthorizer,
)
from btrfs_remote_backup.daemon.manager import DaemonState, JobManager

NOW = datetime(2026, 9, 5, 12, 0, 0)


class RecordingAuthorizer(PolkitAuthorizer):
    """Records checks; optionally denies a specific action."""

    def __init__(self, deny: str | None = None) -> None:
        super().__init__(bus=None, enabled=True)
        self.deny = deny
        self.checked: list[str] = []

    async def check(self, action: str) -> None:
        self.checked.append(action)
        if action == self.deny:
            raise NotAuthorized(f"denied {action}")


@pytest.fixture
def config(tmp_path) -> Config:
    (tmp_path / "live" / "home").mkdir(parents=True)
    (tmp_path / "dest" / "home").mkdir(parents=True)
    return Config(
        snapshot_base=tmp_path / "snaps",
        state_path=tmp_path / "state.db",
        lock_path=tmp_path / "run.lock",
        sources=(
            Source(subvolume=tmp_path / "live" / "home", name="home"),
            Source(subvolume=tmp_path / "live" / "root", name="root"),
        ),
        destination=Destination(type="local", path=tmp_path / "dest"),
        retention=RetentionPolicy(),
        local_retention=LocalRetention(),
        behaviour=Behaviour(allow_full_send="ask", notify="errors"),
        schedule=Schedule(mode="hourly"),
    )


@pytest.fixture
def iface(config):
    manager = JobManager(config, clock=lambda: NOW)
    authorizer = RecordingAuthorizer()
    return BackupApi(manager, authorizer), manager, authorizer


def test_get_status_returns_strings(iface):
    interface, _manager, _authz = iface
    status = interface.get_status()
    assert status["state"] == "idle"
    assert all(isinstance(value, str) for value in status.values())


def test_status_property_tracks_manager(iface):
    interface, manager, _ = iface
    assert interface.status_value() == "idle"
    manager._set_state(DaemonState.RUNNING)
    assert interface.status_value() == "running"


def test_sources_property(iface):
    interface, _, _ = iface
    assert interface.sources() == ["home", "root"]


async def test_start_backup_authorises_and_delegates(iface, monkeypatch):
    interface, manager, authz = iface
    started: list[tuple] = []
    monkeypatch.setattr(
        manager, "start", lambda sources, force_full: started.append((sources, force_full)) or True
    )
    assert await interface.start_backup(["home"], True) is True
    assert authz.checked == [ACTION_BACKUP]
    assert started == [(["home"], True)]


async def test_start_backup_denied(config):
    manager = JobManager(config, clock=lambda: NOW)
    interface = BackupApi(manager, RecordingAuthorizer(deny=ACTION_BACKUP))
    with pytest.raises(NotAuthorized):
        await interface.start_backup([], False)


async def test_cancel_requires_authorisation(iface):
    interface, _, authz = iface
    assert await interface.cancel_backup() is False  # nothing running
    assert authz.checked == [ACTION_BACKUP]


async def test_pause_with_minutes_sets_deadline(iface):
    interface, manager, _ = iface
    await interface.pause(60)
    assert manager.status.paused_until == datetime(2026, 9, 5, 13, 0, 0)
    assert manager.is_paused


async def test_pause_indefinitely(iface):
    interface, manager, _ = iface
    await interface.pause(0)
    assert manager.status.paused_until is None
    assert manager.status.state == DaemonState.PAUSED


async def test_resume(iface):
    interface, manager, _ = iface
    await interface.pause(0)
    await interface.resume()
    assert manager.status.state == DaemonState.IDLE


async def test_restore_requires_restore_action(iface):
    from btrfs_remote_backup.restore import RestoreError

    interface, _, authz = iface
    # Authorisation happens before the snapshot name is validated.
    with pytest.raises(RestoreError):
        await interface.browse("home", "nope", "")
    assert ACTION_RESTORE in authz.checked


async def test_set_schedule_requires_configure(config):
    manager = JobManager(config, clock=lambda: NOW)
    interface = BackupApi(manager, RecordingAuthorizer(deny=ACTION_CONFIGURE))
    with pytest.raises(NotAuthorized):
        await interface.set_schedule("daily", "")


def test_get_config_exposes_summary(iface):
    interface, _, _ = iface
    config = interface.get_config()
    assert config["schedule"] == "hourly"
    assert config["allow_full_send"] == "ask"
    assert config["destination"].startswith("local:")


def test_list_snapshots_marshals_to_string_maps(iface, config):
    from btrfs_remote_backup.core.snapshots import format_timestamp

    interface, _, _ = iface
    (config.destination.path / "home" / format_timestamp(NOW)).mkdir(parents=True)
    rows = interface.list_snapshots("home")
    assert len(rows) == 1
    assert rows[0]["name"] == format_timestamp(NOW)
    assert all(isinstance(v, str) for v in rows[0].values())


def test_list_runs_marshals_history(iface, config):
    from btrfs_remote_backup.state import StateStore

    interface, _, _ = iface
    with StateStore(config.state_path) as state:
        run_id = state.start_run("home", NOW)
        state.finish_run(run_id, status="success", finished=NOW, strategy="incremental")
    rows = interface.list_runs(10)
    assert rows[0]["source"] == "home"
    assert rows[0]["status"] == "success"
    assert all(isinstance(v, str) for v in rows[0].values())


def test_dbus_layer_emits_status_changes(config, monkeypatch):
    """The D-Bus shell forwards manager updates as signals."""
    from btrfs_remote_backup.daemon.dbus_service import RemoteBackupInterface

    manager = JobManager(config, clock=lambda: NOW)
    interface = RemoteBackupInterface(manager, RecordingAuthorizer())
    emitted: list[str] = []
    monkeypatch.setattr(interface, "StatusChanged", lambda state: emitted.append(state))
    monkeypatch.setattr(interface, "emit_properties_changed", lambda _d: None)
    manager._set_state(DaemonState.RUNNING)
    assert emitted == ["running"]


def test_dbus_layer_emits_worker_updates_on_the_loop_thread(config, monkeypatch):
    """Updates published by a worker thread are emitted on the loop thread.

    dbus-fast is not thread-safe; emitting straight from the backup thread
    corrupted the bus connection and the daemon dropped off the bus.
    """
    import asyncio
    import threading

    from btrfs_remote_backup.daemon.dbus_service import RemoteBackupInterface

    async def scenario() -> list[tuple[str, threading.Thread]]:
        manager = JobManager(config, clock=lambda: NOW)
        interface = RemoteBackupInterface(manager, RecordingAuthorizer())
        emitted: list[tuple[str, threading.Thread]] = []
        monkeypatch.setattr(
            interface,
            "StatusChanged",
            lambda state: emitted.append((state, threading.current_thread())),
        )
        monkeypatch.setattr(interface, "emit_properties_changed", lambda _d: None)
        worker = threading.Thread(target=manager._set_state, args=(DaemonState.RUNNING,))
        worker.start()
        await asyncio.to_thread(worker.join)
        await asyncio.sleep(0)
        return emitted

    emitted = asyncio.run(scenario())
    assert emitted == [("running", threading.main_thread())]


def test_dbus_layer_delegates_to_api(config):
    """Every D-Bus method has a matching API method."""
    from btrfs_remote_backup.daemon.dbus_service import RemoteBackupInterface

    manager = JobManager(config, clock=lambda: NOW)
    interface = RemoteBackupInterface(manager, RecordingAuthorizer())
    for name in (
        "get_status", "start_backup", "cancel_backup", "pause", "resume",
        "list_snapshots", "list_runs", "browse", "restore_paths",
        "restore_subvolume", "get_config", "set_schedule",
    ):
        assert callable(getattr(interface.api, name))


async def test_authorizer_disabled_allows_everything():
    authorizer = PolkitAuthorizer(bus=None, enabled=False)
    await authorizer.check(ACTION_CONFIGURE)  # must not raise


def test_interface_introspects_with_expected_signatures(config):
    """Guards the wire contract: names and D-Bus type signatures."""
    from btrfs_remote_backup.daemon.dbus_service import INTERFACE, RemoteBackupInterface

    manager = JobManager(config, clock=lambda: NOW)
    interface = RemoteBackupInterface(manager, RecordingAuthorizer())
    xml = interface.introspect()

    assert xml.name == INTERFACE
    def sig_in(name: str) -> str:
        method = next(m for m in xml.methods if m.name == name)
        return "".join(arg.signature for arg in method.in_args)

    def sig_out(name: str) -> str:
        method = next(m for m in xml.methods if m.name == name)
        return "".join(arg.signature for arg in method.out_args)

    assert sig_in("StartBackup") == "asb"
    assert sig_out("StartBackup") == "b"
    assert sig_out("GetStatus") == "a{ss}"
    assert sig_out("ListSnapshots") == "aa{ss}"
    assert sig_in("RestorePaths") == "ssassb"
    assert sig_in("Pause") == "i"
    assert sig_out("BrowseSnapshot") == "aa{ss}"

    signals = {s.name: s for s in xml.signals}
    assert "".join(a.signature for a in signals["ProgressChanged"].args) == "sssxxxxx"
    assert "StatusChanged" in signals

    properties = {p.name for p in xml.properties}
    assert {"Status", "LastSuccess", "LastError", "Sources"} <= properties
