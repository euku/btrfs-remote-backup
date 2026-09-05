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

import logging
from datetime import timedelta

from ..restore import RestoreService
from .authz import ACTION_BACKUP, ACTION_CONFIGURE, ACTION_RESTORE, PolkitAuthorizer
from .manager import JobManager

log = logging.getLogger(__name__)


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
        self.restore_service = restore or RestoreService(manager.config)

    # ---- status ----------------------------------------------------------

    def get_status(self) -> dict[str, str]:
        return self.manager.status.as_dict()

    def status_value(self) -> str:
        return self.manager.status.state.value

    def last_success(self) -> str:
        last = self.manager.status.last_success
        return last.isoformat() if last else ""

    def last_error(self) -> str:
        return self.manager.status.last_error

    def sources(self) -> list[str]:
        return [source.name for source in self.manager.config.sources]

    # ---- control ---------------------------------------------------------

    async def start_backup(self, sources: list[str], full: bool) -> bool:
        await self.authorizer.check(ACTION_BACKUP)
        started = self.manager.start(sources, force_full=full)
        if not started:
            log.info("StartBackup ignored: a run is already in progress")
        return started

    async def cancel_backup(self) -> bool:
        await self.authorizer.check(ACTION_BACKUP)
        return self.manager.cancel()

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

    def list_runs(self, limit: int) -> list[dict[str, str]]:
        return [
            {
                "source": run.source,
                "started": run.started.isoformat(),
                "finished": run.finished.isoformat() if run.finished else "",
                "status": run.status,
                "strategy": run.strategy or "",
                "snapshot": run.snapshot or "",
                "message": run.message or "",
            }
            for run in self.restore_service.list_runs(limit or 20)
        ]

    # ---- restore ---------------------------------------------------------

    async def browse(self, source: str, name: str, subpath: str) -> list[dict[str, str]]:
        await self.authorizer.check(ACTION_RESTORE)
        return [entry.as_dict() for entry in self.restore_service.browse(source, name, subpath)]

    async def restore_paths(
        self, source: str, name: str, paths: list[str], target: str, overwrite: bool
    ) -> str:
        await self.authorizer.check(ACTION_RESTORE)
        result = self.restore_service.restore_paths(
            source, name, list(paths), target or None, overwrite=overwrite
        )
        return result.destination_str

    async def restore_subvolume(self, source: str, name: str) -> str:
        await self.authorizer.check(ACTION_RESTORE)
        return str(self.restore_service.restore_subvolume(source, name))

    # ---- configuration ---------------------------------------------------

    def get_config(self) -> dict[str, str]:
        config = self.manager.config
        dest = config.destination
        return {
            "destination": f"{dest.type}:{dest.path}",
            "host": dest.host or "",
            "schedule": config.schedule.mode,
            "allow_full_send": config.behaviour.allow_full_send,
            "notify": config.behaviour.notify,
            "snapshot_base": str(config.snapshot_base),
        }

    async def set_schedule(self, mode: str, custom: str) -> bool:
        await self.authorizer.check(ACTION_CONFIGURE)
        from .scheduler import write_timer_override

        write_timer_override(mode, custom or None)
        return True
