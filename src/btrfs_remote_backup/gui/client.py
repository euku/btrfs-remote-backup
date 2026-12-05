"""Client side of ``io.github.euku.BtrfsRemoteBackup1``.

Wraps the D-Bus proxy so the GUI never touches dbus-fast directly, and so tests
can substitute a fake client with the same surface.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any, Protocol

from ..journal import audited

log = logging.getLogger(__name__)

BUS_NAME = "io.github.euku.BtrfsRemoteBackup1"
OBJECT_PATH = "/io/github/euku/BtrfsRemoteBackup1"
INTERFACE = "io.github.euku.BtrfsRemoteBackup1"


class BackupClient(Protocol):
    """The operations the GUI needs from the daemon."""

    async def get_status(self, timeout: float | None = None) -> dict[str, str]: ...
    async def start_backup(self, sources: list[str], full: bool) -> bool: ...
    async def cancel_backup(self) -> bool: ...
    async def pause(self, minutes: int) -> bool: ...
    async def resume(self) -> bool: ...
    async def pause_transfer(self) -> bool: ...
    async def resume_transfer(self) -> bool: ...
    async def list_snapshots(self, source: str) -> list[dict[str, str]]: ...
    async def list_all_snapshots(self) -> list[dict[str, str]]: ...
    async def list_runs(self, limit: int) -> list[dict[str, str]]: ...
    async def browse(self, source: str, name: str, subpath: str) -> list[dict[str, str]]: ...
    async def restore_paths(
        self, source: str, name: str, paths: list[str], target: str, overwrite: bool
    ) -> str: ...
    async def get_config(self) -> dict[str, str]: ...
    async def get_config_file(self) -> str: ...
    async def set_schedule(self, mode: str, custom: str) -> bool: ...
    async def set_retention(
        self,
        keep_all_hours: int,
        keep_hourly: int,
        keep_daily: int,
        keep_weekly: int,
        keep_monthly: int,
        keep_yearly: int,
        keep_local_snapshots: int,
    ) -> bool: ...


class DBusBackupClient:
    """Talks to the daemon over the system bus."""

    def __init__(self, use_session_bus: bool = False) -> None:
        self.use_session_bus = use_session_bus
        self._bus: Any = None
        self._iface: Any = None
        self._status_handlers: list[Callable[[str], None]] = []
        self._progress_handlers: list[
            Callable[[str, str, str, int, int, int, int, int], None]
        ] = []

    async def connect(self) -> None:
        from dbus_fast import BusType
        from dbus_fast.aio import MessageBus

        bus_type = BusType.SESSION if self.use_session_bus else BusType.SYSTEM
        if self._bus is not None:
            # Reconnecting: drop the old connection instead of leaking it.
            try:
                self._bus.disconnect()
            except Exception:  # noqa: BLE001
                pass
            self._bus = None
            self._iface = None
        self._bus = await MessageBus(bus_type=bus_type).connect()
        introspection = await self._bus.introspect(BUS_NAME, OBJECT_PATH)
        proxy = self._bus.get_proxy_object(BUS_NAME, OBJECT_PATH, introspection)
        self._iface = proxy.get_interface(INTERFACE)
        self._iface.on_status_changed(self._dispatch_status)
        self._iface.on_progress_changed(self._dispatch_progress)
        log.info("connected to %s", BUS_NAME)

    def disconnect(self) -> None:
        if self._bus is not None:
            try:
                self._bus.disconnect()
            except Exception:  # noqa: BLE001
                pass
        self._bus = None
        self._iface = None

    @property
    def connected(self) -> bool:
        return self._iface is not None

    # ---- signals ---------------------------------------------------------

    def on_status_changed(self, handler: Callable[[str], None]) -> None:
        self._status_handlers.append(handler)

    def on_progress_changed(
        self, handler: Callable[[str, str, str, int, int, int, int, int], None]
    ) -> None:
        self._progress_handlers.append(handler)

    def _dispatch_status(self, state: str) -> None:
        for handler in self._status_handlers:
            handler(state)

    def _dispatch_progress(
        self,
        source: str,
        stage: str,
        message: str,
        current: int,
        total: int,
        bytes_sent: int = 0,
        speed_bps: int = 0,
        elapsed: int = 0,
    ) -> None:
        for handler in self._progress_handlers:
            handler(source, stage, message, current, total, bytes_sent, speed_bps, elapsed)

    # ---- methods ---------------------------------------------------------

    def _require(self) -> Any:
        if self._iface is None:
            raise RuntimeError("not connected to the backup service")
        return self._iface

    async def get_status(self, timeout: float | None = None) -> dict[str, str]:
        """Current daemon status.

        With ``timeout``, a daemon that accepts the call but never answers
        (hung, or blocked in a long operation) counts as unreachable instead
        of stalling the caller forever.
        """
        try:
            call = self._require().call_get_status()
            if timeout is None:
                return await call
            return await asyncio.wait_for(call, timeout)
        except Exception:
            self._iface = None
            raise

    # Every method that asks the daemon to change something is recorded as a
    # user action here, so the tray, the GUI windows and the CLI share one
    # audit trail.  ``refused`` means the daemon declined (e.g. already busy).

    async def start_backup(self, sources: list[str] | None = None, full: bool = False) -> bool:
        with audited("start-backup", sources=sources or ["all"], full=full) as record:
            started = await self._require().call_start_backup(sources or [], full)
            if not started:
                record.outcome = "refused"
        return started

    async def cancel_backup(self) -> bool:
        with audited("cancel-backup") as record:
            cancelled = await self._require().call_cancel_backup()
            if not cancelled:
                record.outcome = "refused"
        return cancelled

    async def pause(self, minutes: int) -> bool:
        with audited("pause-backups", minutes=minutes) as record:
            paused = await self._require().call_pause(minutes)
            if not paused:
                record.outcome = "refused"
        return paused

    async def resume(self) -> bool:
        with audited("resume-backups") as record:
            resumed = await self._require().call_resume()
            if not resumed:
                record.outcome = "refused"
        return resumed

    async def pause_transfer(self) -> bool:
        with audited("pause-transfer") as record:
            paused = await self._require().call_pause_transfer()
            if not paused:
                record.outcome = "refused"
        return paused

    async def resume_transfer(self) -> bool:
        with audited("resume-transfer") as record:
            resumed = await self._require().call_resume_transfer()
            if not resumed:
                record.outcome = "refused"
        return resumed

    async def list_snapshots(self, source: str) -> list[dict[str, str]]:
        return await self._require().call_list_snapshots(source)

    async def list_all_snapshots(self) -> list[dict[str, str]]:
        return await self._require().call_list_all_snapshots()

    async def list_runs(self, limit: int = 20) -> list[dict[str, str]]:
        return await self._require().call_list_runs(limit)

    async def browse(self, source: str, name: str, subpath: str = "") -> list[dict[str, str]]:
        return await self._require().call_browse_snapshot(source, name, subpath)

    async def restore_paths(
        self,
        source: str,
        name: str,
        paths: list[str],
        target: str = "",
        overwrite: bool = False,
    ) -> str:
        with audited(
            "restore-files",
            source=source,
            snapshot=name,
            paths=paths,
            target=target or None,
            overwrite=overwrite,
        ) as record:
            where = await self._require().call_restore_paths(
                source, name, paths, target, overwrite
            )
            record.details["restored_to"] = where
        return where

    async def get_config(self) -> dict[str, str]:
        return await self._require().call_get_config()

    async def get_config_file(self) -> str:
        return await self._require().call_get_config_file()

    async def set_schedule(self, mode: str, custom: str = "") -> bool:
        with audited("set-schedule", mode=mode, custom=custom or None) as record:
            changed = await self._require().call_set_schedule(mode, custom)
            if not changed:
                record.outcome = "refused"
        return changed

    async def set_retention(
        self,
        keep_all_hours: int,
        keep_hourly: int,
        keep_daily: int,
        keep_weekly: int,
        keep_monthly: int,
        keep_yearly: int,
        keep_local_snapshots: int,
    ) -> bool:
        with audited(
            "set-retention",
            keep_all_hours=keep_all_hours,
            keep_hourly=keep_hourly,
            keep_daily=keep_daily,
            keep_weekly=keep_weekly,
            keep_monthly=keep_monthly,
            keep_yearly=keep_yearly,
            keep_local_snapshots=keep_local_snapshots,
        ) as record:
            changed = await self._require().call_set_retention(
                keep_all_hours,
                keep_hourly,
                keep_daily,
                keep_weekly,
                keep_monthly,
                keep_yearly,
                keep_local_snapshots,
            )
            if not changed:
                record.outcome = "refused"
        return changed

    async def sources(self) -> list[str]:
        return await self._require().get_sources()
