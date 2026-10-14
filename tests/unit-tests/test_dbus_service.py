"""Daemon API behaviour, exercised without a bus.

The D-Bus layer is a thin shell over :class:`BackupApi` (dbus-fast replaces
decorated method bodies, so they cannot be called in-process). These tests
cover the API: authorisation, delegation and marshalling.
"""

from __future__ import annotations

from datetime import datetime, timedelta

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
        state.finish_run(
            run_id, status="success", finished=NOW, strategy="incremental", bytes_sent=42
        )
        state.start_run("root", NOW + timedelta(seconds=1))
    rows = interface.list_runs(10)
    assert rows[1]["source"] == "home"
    assert rows[1]["status"] == "success"
    assert rows[1]["bytes_sent"] == "42"
    assert rows[0]["bytes_sent"] == ""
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
    assert sig_out("PauseTransfer") == "b"
    assert sig_out("ResumeTransfer") == "b"
    assert sig_out("ListAllSnapshots") == "aa{ss}"
    assert sig_out("GetConfigFile") == "s"
    assert sig_out("BrowseSnapshot") == "aa{ss}"

    signals = {s.name: s for s in xml.signals}
    assert "".join(a.signature for a in signals["ProgressChanged"].args) == "sssxxxxx"
    assert "StatusChanged" in signals

    properties = {p.name for p in xml.properties}
    assert {"Status", "LastSuccess", "LastError", "Sources"} <= properties


async def test_transfer_pause_requires_authorisation_and_a_running_backup(iface):
    interface, manager, authz = iface
    assert await interface.pause_transfer() is False  # nothing running
    assert await interface.resume_transfer() is False
    assert authz.checked == [ACTION_BACKUP, ACTION_BACKUP]

    manager._active.set()  # pretend a run is in progress
    assert await interface.pause_transfer() is True
    assert manager._control.paused
    assert interface.get_status()["transfer_paused"] == "true"
    assert await interface.resume_transfer() is True
    assert not manager._control.paused
    assert interface.get_status()["transfer_paused"] == "false"


async def test_transfer_pause_denied(config):
    manager = JobManager(config, clock=lambda: NOW)
    manager._active.set()
    interface = BackupApi(manager, RecordingAuthorizer(deny=ACTION_BACKUP))
    with pytest.raises(NotAuthorized):
        await interface.pause_transfer()
    assert not manager._control.paused


def test_status_includes_transfer_figures(iface):
    from btrfs_remote_backup.daemon.manager import Progress

    interface, manager, _ = iface
    manager.status.progress = Progress(
        source="home", stage="transfer", bytes_sent=4096, speed_bps=1024.4, elapsed=3.25
    )
    status = interface.get_status()
    assert status["bytes_sent"] == "4096"
    assert status["speed_bps"] == "1024"
    assert status["elapsed"] == "3.2"


async def test_get_config_file_reads_the_file_as_the_daemon(iface, tmp_path):
    interface, manager, authz = iface
    path = tmp_path / "config.toml"
    path.write_text("version = 2\n")
    manager.config_path = path
    assert await interface.get_config_file() == "version = 2\n"
    assert authz.checked == [ACTION_BACKUP]
    path.unlink()
    assert await interface.get_config_file() == ""


async def test_get_config_file_denied(config, tmp_path):
    manager = JobManager(config, clock=lambda: NOW, config_path=tmp_path / "c.toml")
    interface = BackupApi(manager, RecordingAuthorizer(deny=ACTION_BACKUP))
    with pytest.raises(NotAuthorized):
        await interface.get_config_file()


def test_snapshot_inventory_lists_both_sides_and_reports_errors(config):
    from btrfs_remote_backup.core.snapshots import Snapshot
    from btrfs_remote_backup.daemon.api import snapshot_inventory

    class FakeBtrfs:
        def list_snapshot_dirs(self, base):
            if base.name == "root":
                raise OSError("no such directory")
            return [base / "2026-09-05_11-00-00", base / "not-a-snapshot"]

    class FakeDestination:
        def list_snapshots(self, name):
            return [
                Snapshot.from_path(
                    name, config.destination.path / name / stamp, location="destination"
                )
                for stamp in ("2026-09-04_10-00-00", "2026-09-05_11-00-00")
            ]

    rows = snapshot_inventory(config, FakeBtrfs(), FakeDestination())
    home = [r for r in rows if r["source"] == "home"]
    assert [(r["location"], r["name"]) for r in home] == [
        ("local", "2026-09-05_11-00-00"),
        ("destination", "2026-09-05_11-00-00"),
        ("destination", "2026-09-04_10-00-00"),
    ]
    root_local = [r for r in rows if r["source"] == "root" and r["location"] == "local"]
    assert root_local == [
        {"source": "root", "location": "local", "name": "", "created": "", "path": "",
         "error": "no such directory"}
    ]
    assert all(set(r) == {"source", "location", "name", "created", "path", "error"} for r in rows)


async def test_schedule_change_keeps_what_settings_wrote_to_the_file(
    config, tmp_path, isolated_systemd
):
    from dataclasses import replace

    from btrfs_remote_backup.config import load_config
    from btrfs_remote_backup.core.setup import config_to_dict, save_config_toml

    path = tmp_path / "config.toml"
    on_disk = replace(config, destination=replace(config.destination, path=tmp_path / "new"))
    save_config_toml(config_to_dict(on_disk), path)
    manager = JobManager(config, clock=lambda: NOW, config_path=path)  # stale copy
    interface = BackupApi(manager, RecordingAuthorizer())

    assert await interface.set_schedule("daily", "")
    assert load_config(path).destination.path == tmp_path / "new"
    assert load_config(path).schedule.mode == "daily"
    assert manager.config.destination.path == tmp_path / "new"
    assert "OnCalendar=daily" in isolated_systemd.override_file.read_text()
    assert ("enable", "--now", "--no-block", "btrfs-remote-backup.timer") in (
        isolated_systemd.systemctl
    )

    assert await interface.set_retention(1, 2, 3, 4, 5, 6, 7)
    assert load_config(path).destination.path == tmp_path / "new"
    assert load_config(path).retention.keep_daily == 3


async def test_list_all_snapshots_denied(config):
    manager = JobManager(config, clock=lambda: NOW)
    interface = BackupApi(manager, RecordingAuthorizer(deny=ACTION_BACKUP))
    with pytest.raises(NotAuthorized):
        await interface.list_all_snapshots()


def test_status_follows_an_edited_destination(config, tmp_path):
    # Regression: after switching the destination in the config file the
    # status window kept showing the old destination's check result.
    from dataclasses import replace

    from btrfs_remote_backup.core.setup import config_to_dict, save_config_toml

    path = tmp_path / "config.toml"
    save_config_toml(config_to_dict(config), path)
    manager = JobManager(config, clock=lambda: NOW, config_path=path)
    manager._destination_check_enabled = True
    manager.status.destination_check = "failed"
    manager.status.destination_error = "destination request failed: ssh://old"
    interface = BackupApi(manager, RecordingAuthorizer())

    new_dest = tmp_path / "new-dest"
    (new_dest / "home").mkdir(parents=True)
    save_config_toml(
        config_to_dict(replace(config, destination=Destination(type="local", path=new_dest))),
        path,
    )

    status = interface.get_status()
    assert "ssh://old" not in status["destination_error"]
    assert status["destination_check"] in {"pending", "reachable"}
    assert manager.config.destination.path == new_dest
    assert interface.restore_service.destination.describe().endswith(str(new_dest))


async def test_default_restore_target_is_in_the_callers_home(config, tmp_path, monkeypatch):
    # Regression (system test S4): the daemon's own home is /root, read-only
    # under ProtectHome=, and a folder created there is out of the user's reach.
    import os
    import pwd
    from types import SimpleNamespace

    from btrfs_remote_backup.core.snapshots import format_timestamp

    name = format_timestamp(NOW)
    (config.destination.path / "home" / name).mkdir()
    (config.destination.path / "home" / name / "file.txt").write_text("data")
    home = tmp_path / "alice-home"
    home.mkdir()
    monkeypatch.setattr(
        pwd, "getpwuid",
        lambda uid: SimpleNamespace(pw_dir=str(home), pw_uid=os.getuid(), pw_gid=os.getgid()),
    )

    class CallerAuthorizer(RecordingAuthorizer):
        async def caller_uid(self):
            return 1000

    interface = BackupApi(JobManager(config, clock=lambda: NOW), CallerAuthorizer())
    where = await interface.restore_paths("home", name, ["file.txt"], "", False)
    assert where == str(home / f"Restored {name}")
    assert (home / f"Restored {name}" / "file.txt").read_text() == "data"
    # An explicit target is used as given.
    explicit = tmp_path / "picked"
    assert await interface.restore_paths("home", name, ["file.txt"], str(explicit), False) == str(
        explicit
    )


# ---- before setup -----------------------------------------------------------


@pytest.fixture
def unconfigured_api(tmp_path):
    manager = JobManager.unconfigured(tmp_path / "config.toml", clock=lambda: NOW)
    manager.start_destination_check = lambda: None
    return BackupApi(manager, RecordingAuthorizer()), manager


async def test_unconfigured_daemon_answers_without_a_config(unconfigured_api, caplog):
    api, manager = unconfigured_api
    assert api.get_status()["state"] == "setup-required"
    assert api.sources() == []
    assert api.list_runs(10) == []
    assert api.list_snapshots("home") == []
    assert await api.list_all_snapshots() == []
    assert await api.get_config_file() == ""
    with caplog.at_level("WARNING"):
        api.get_config()
    assert "cannot reload" not in caplog.text


async def test_unconfigured_daemon_starts_no_backup(unconfigured_api):
    from btrfs_remote_backup.errors import ConfigError

    api, manager = unconfigured_api
    assert await api.start_scheduled_backup(ignore_conditions=True) is False
    with pytest.raises(ConfigError):
        await api.start_backup([], False)
    assert not manager.is_running
    assert manager.status.state == DaemonState.SETUP_REQUIRED


async def test_unconfigured_daemon_picks_up_the_config_on_the_next_call(
    unconfigured_api, config
):
    from btrfs_remote_backup.core.setup import config_to_dict, save_config_toml

    api, manager = unconfigured_api
    save_config_toml(config_to_dict(config), manager.config_path)
    assert api.get_status()["state"] == "idle"
    assert api.sources() == ["home", "root"]


def test_interface_can_be_built_over_the_placeholder_config(tmp_path):
    # serve() exports the interface before any configuration exists.
    from btrfs_remote_backup.daemon.dbus_service import RemoteBackupInterface

    manager = JobManager.unconfigured(tmp_path / "config.toml", clock=lambda: NOW)
    api = RemoteBackupInterface(manager, RecordingAuthorizer()).api
    assert api.get_status()["state"] == "setup-required"
    assert api.sources() == []
    assert api.list_runs(5) == []
    assert api.get_config()["language"] == "auto"
