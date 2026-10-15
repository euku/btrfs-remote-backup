"""The daemon's API, independent of D-Bus.

:mod:`btrfs_remote_backup.daemon.dbus_service` is a thin marshalling layer over
this class.  Keeping the logic here means it is directly unit-testable (the
dbus-fast decorators replace method bodies, so decorated methods cannot be
called in-process), and it leaves room for a second transport later without
duplicating authorisation or conversion rules.

Every method returns plain, already-marshalled data: strings and lists of
string maps, matching the D-Bus signatures.
"""

from __future__ import annotations

import asyncio
import logging
import pwd
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

from ..config import Config, RetentionPolicy
from ..errors import ConfigError
from ..restore import RestoreService
from .authz import ACTION_BACKUP, ACTION_CONFIGURE, ACTION_RESTORE, PolkitAuthorizer
from .manager import JobManager

log = logging.getLogger(__name__)


def snapshot_inventory(
    config: Config, btrfs: Any, destination: Any
) -> list[dict[str, str]]:
    """Local and destination snapshots of every configured source.

    The GUI counterpart of ``btrfs-remote-backup list``.  A side that cannot
    be listed (destination offline, snapshot directory missing) yields one row
    with an ``error`` instead of failing the whole inventory.
    """
    from ..core.snapshots import Snapshot

    dest_location = "remote" if config.destination.is_remote else "destination"
    rows: list[dict[str, str]] = []
    for source in config.sources:
        sides = (
            (
                "local",
                lambda name=source.name: [
                    snapshot
                    for path in btrfs.list_snapshot_dirs(config.snapshot_base / name)
                    if (snapshot := Snapshot.from_path(name, path)) is not None
                ],
            ),
            (dest_location, lambda name=source.name: destination.list_snapshots(name)),
        )
        for location, lister in sides:
            try:
                snapshots = lister()
            except Exception as exc:  # noqa: BLE001 - shown in the GUI
                log.warning("could not list %s snapshots of %s: %s", location, source.name, exc)
                rows.append(
                    {"source": source.name, "location": location, "name": "",
                     "created": "", "path": "", "error": str(exc).splitlines()[0]}
                )
                continue
            for snapshot in sorted(snapshots, key=lambda s: s.created, reverse=True):
                rows.append(
                    {
                        "source": source.name,
                        "location": location,
                        "name": snapshot.name,
                        "created": snapshot.created.isoformat(),
                        "path": str(snapshot.path),
                        "error": "",
                    }
                )
    return rows


class BackupApi:
    """Authorised operations exposed to clients."""

    def __init__(
        self,
        manager: JobManager,
        authorizer: PolkitAuthorizer,
        restore: RestoreService | None = None,
    ) -> None:
        self.manager = manager
        self.authorizer = authorizer
        # An injected service (tests) is kept; the default one follows reloads.
        self._own_restore = restore is None
        self.restore_service = restore or RestoreService(manager.config)

    def _refresh_config(self) -> None:
        """Adopt an edited configuration file before acting on it.

        GetStatus is polled by the tray and the status window, so a changed
        destination is re-checked within seconds of being saved.
        """
        self.manager.reload_config_if_changed()
        # Compared by identity: a reload may also happen inside manager.start().
        if self._own_restore and self.restore_service.config is not self.manager.config:
            self.restore_service = RestoreService(self.manager.config)

    # ---- status ----------------------------------------------------------

    def get_status(self) -> dict[str, str]:
        self._refresh_config()
        self.manager.refresh_space()
        return self.manager.status.as_dict()

    def status_value(self) -> str:
        return self.manager.status.state.value

    def last_success(self) -> str:
        last = self.manager.status.last_success
        return last.isoformat() if last else ""

    def last_error(self) -> str:
        return self.manager.status.last_error

    def sources(self) -> list[str]:
        self._refresh_config()
        if not self.manager.configured:
            return []
        return [source.name for source in self.manager.config.sources]

    # ---- control ---------------------------------------------------------

    async def start_backup(self, sources: list[str], full: bool) -> bool:
        await self.authorizer.check(ACTION_BACKUP)
        started = self.manager.start(sources, force_full=full)
        if not started:
            log.info("StartBackup ignored: a run is already in progress")
        return started

    async def start_scheduled_backup(self, ignore_conditions: bool = False) -> bool:
        """Request the scheduled job from the already-running daemon.

        The systemd timer is only a wake-up mechanism.  This keeps scheduled
        and interactive requests in the same queue and makes it impossible for
        the timer to create a second backup engine.
        """
        await self.authorizer.check(ACTION_BACKUP)
        self._refresh_config()
        if not self.manager.configured:
            log.info("scheduled backup skipped: not configured yet")
            return False
        if self.manager.is_paused:
            log.info("scheduled backup skipped: backups are paused")
            return False
        if not ignore_conditions:
            from .scheduler import should_run_now

            allowed, reason = should_run_now(self.manager.config)
            if not allowed:
                log.info("scheduled backup skipped: %s", reason)
                return False
        return self.manager.start([], force_full=False)

    async def cancel_backup(self) -> bool:
        await self.authorizer.check(ACTION_BACKUP)
        return self.manager.cancel()

    async def pause_transfer(self) -> bool:
        """Hold the running transfer; False when no backup is running."""
        await self.authorizer.check(ACTION_BACKUP)
        return self.manager.pause_transfer()

    async def resume_transfer(self) -> bool:
        await self.authorizer.check(ACTION_BACKUP)
        return self.manager.resume_transfer()

    async def pause(self, minutes: int) -> bool:
        """Pause automatic runs; ``minutes <= 0`` pauses indefinitely."""
        await self.authorizer.check(ACTION_BACKUP)
        until = (
            self.manager.clock() + timedelta(minutes=minutes) if minutes > 0 else None
        )
        self.manager.pause(until)
        return True

    async def resume(self) -> bool:
        await self.authorizer.check(ACTION_BACKUP)
        self.manager.resume()
        return True

    # ---- inventory -------------------------------------------------------

    def list_snapshots(self, source: str) -> list[dict[str, str]]:
        self._refresh_config()
        if not self.manager.configured:
            return []
        return [
            {
                "source": s.source,
                "name": s.name,
                "created": s.created.isoformat(),
                "path": str(s.path),
                "uuid": s.uuid or "",
                "location": s.location,
            }
            for s in self.restore_service.list_snapshots(source)
        ]

    async def list_all_snapshots(self) -> list[dict[str, str]]:
        """Snapshot inventory of all sources, both sides (see ``list``).

        Listing the destination may take seconds over SSH, so it runs in a
        thread: the event loop must stay free for CancelBackup and status.
        """
        await self.authorizer.check(ACTION_BACKUP)
        self._refresh_config()
        if not self.manager.configured:
            return []
        from ..core.btrfs import Btrfs
        from ..core.remote import make_destination
        from ..core.runner import Runner
        from ..core.space import space_cache_path

        config = self.manager.config
        runner = Runner()
        return await asyncio.to_thread(
            snapshot_inventory,
            config,
            Btrfs(runner),
            make_destination(
                config.destination, runner, space_cache=space_cache_path(config.state_path)
            ),
        )

    def list_runs(self, limit: int) -> list[dict[str, str]]:
        self._refresh_config()
        # The placeholder's default state path may hold an old history.
        if not self.manager.configured:
            return []
        return [
            {
                "source": run.source,
                "started": run.started.isoformat(),
                "finished": run.finished.isoformat() if run.finished else "",
                "status": run.status,
                "strategy": run.strategy or "",
                "snapshot": run.snapshot or "",
                "message": run.message or "",
                "bytes_sent": "" if run.bytes_sent is None else str(run.bytes_sent),
            }
            for run in self.restore_service.list_runs(limit or 20)
        ]

    # ---- restore ---------------------------------------------------------

    async def browse(self, source: str, name: str, subpath: str) -> list[dict[str, str]]:
        await self.authorizer.check(ACTION_RESTORE)
        self._refresh_config()
        # In a thread: on an SSH destination this is a round trip to the
        # backup host, and the event loop must keep serving the bus meanwhile.
        entries = await asyncio.to_thread(self.restore_service.browse, source, name, subpath)
        return [entry.as_dict() for entry in entries]

    async def restore_paths(
        self, source: str, name: str, paths: list[str], target: str, overwrite: bool
    ) -> str:
        await self.authorizer.check(ACTION_RESTORE)
        self._refresh_config()
        home: Path | None = None
        owner: tuple[int, int] | None = None
        if not target:
            # The default "Restored <snapshot>" folder belongs in the caller's
            # home, not in the daemon's (/root), and to the caller.
            uid = await self.authorizer.caller_uid() if self.authorizer else None
            if uid is not None:
                try:
                    account = pwd.getpwuid(uid)
                except KeyError:
                    account = None
                if account is not None:
                    home = Path(account.pw_dir)
                    owner = (account.pw_uid, account.pw_gid)
        result = await asyncio.to_thread(
            self.restore_service.restore_paths,
            source,
            name,
            list(paths),
            target or None,
            overwrite=overwrite,
            home=home,
            owner=owner,
        )
        return result.destination_str

    async def restore_subvolume(self, source: str, name: str) -> str:
        await self.authorizer.check(ACTION_RESTORE)
        self._refresh_config()
        restored = await asyncio.to_thread(self.restore_service.restore_subvolume, source, name)
        return str(restored)

    # ---- configuration ---------------------------------------------------

    def get_config(self) -> dict[str, str]:
        # From the file, not the startup copy: ``language`` and other settings
        # may have been changed (e.g. by the CLI) since the daemon started.
        config = self._current_config()
        dest = config.destination
        retention = config.retention
        return {
            "destination": f"{dest.type}:{dest.path}",
            "host": dest.host or "",
            "port": str(dest.port),
            "user": dest.user or "",
            "schedule": config.schedule.mode,
            "require_network": config.schedule.require_network,
            "on_ac_only": "true" if config.schedule.on_ac_only else "false",
            "skip_if_metered": "true" if config.schedule.skip_if_metered else "false",
            "allow_full_send": config.behaviour.allow_full_send,
            "notify": config.behaviour.notify,
            "snapshot_base": str(config.snapshot_base),
            "keep_all_hours": str(retention.keep_all_hours),
            "keep_hourly": str(retention.keep_hourly),
            "keep_daily": str(retention.keep_daily),
            "keep_weekly": str(retention.keep_weekly),
            "keep_monthly": str(retention.keep_monthly),
            "keep_yearly": str(retention.keep_yearly),
            "keep_local_snapshots": str(config.local_retention.keep_snapshots),
            "language": config.language,
        }

    def _current_config(self) -> Config:
        """The configuration on disk, falling back to the loaded one.

        The settings window writes the whole file and then asks the daemon to
        apply the schedule and retention.  Starting from the daemon's
        startup copy would write the old sources/destination back over what
        the user just saved.
        """
        path = self.manager.config_path
        if path is not None and (self.manager.configured or path.exists()):
            from ..config import load_config

            try:
                return load_config(path)
            except Exception as exc:  # noqa: BLE001 - keep the running config
                log.warning("cannot reload %s, using the loaded configuration: %s", path, exc)
        return self.manager.config

    async def get_config_file(self) -> str:
        """The configuration file as TOML, read with the daemon's privileges.

        The file is root-owned and not readable by the desktop user, yet the
        settings window must show the real values -- showing defaults would
        let the next save overwrite the configuration with them.  Returns ""
        when the file does not exist.
        """
        await self.authorizer.check(ACTION_BACKUP)
        path = self.manager.config_path
        if path is None:
            from ..core.setup import config_to_dict, render_config_toml

            return render_config_toml(config_to_dict(self.manager.config))
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return ""

    async def set_retention(
        self,
        keep_all_hours: int,
        keep_hourly: int,
        keep_daily: int,
        keep_weekly: int,
        keep_monthly: int,
        keep_yearly: int,
        keep_local_snapshots: int | None = None,
    ) -> bool:
        await self.authorizer.check(ACTION_CONFIGURE)
        policy = RetentionPolicy(
            keep_all_hours=keep_all_hours,
            keep_hourly=keep_hourly,
            keep_daily=keep_daily,
            keep_weekly=keep_weekly,
            keep_monthly=keep_monthly,
            keep_yearly=keep_yearly,
        )
        policy.validate()
        config = replace(self._current_config(), retention=policy)
        if keep_local_snapshots is not None:
            from ..config import LocalRetention

            local = LocalRetention(keep_snapshots=keep_local_snapshots)
            local.validate()
            config = replace(config, local_retention=local)
        self.manager.update_config(config)
        return True

    async def set_schedule(self, mode: str, custom: str) -> bool:
        await self.authorizer.check(ACTION_CONFIGURE)
        current = self._current_config()
        schedule = replace(current.schedule, mode=mode, custom=custom or None)
        schedule.validate()
        self.manager.update_config(replace(current, schedule=schedule))
        error = self.manager.apply_schedule()
        if error:
            raise ConfigError(f"the schedule was saved, but the timer was not updated: {error}")
        return True
