"""D-Bus interface ``io.github.euku.BtrfsRemoteBackup1``.

Exported on the system bus at ``/io/github/euku/BtrfsRemoteBackup1``.  This module is
intentionally a thin shell: every method forwards to :class:`BackupApi`, which
holds the logic and the authorisation calls.  dbus-fast's decorators replace
method bodies at class-creation time, so keeping them empty of logic is what
makes the daemon testable.
"""

from __future__ import annotations

import asyncio
import logging

from dbus_fast import MessageType, PropertyAccess
from dbus_fast.service import ServiceInterface, dbus_property, method, signal

from ..restore import RestoreService
from .api import BackupApi
from .authz import CALLER, PolkitAuthorizer
from .manager import JobManager, Progress, Status

log = logging.getLogger(__name__)

BUS_NAME = "io.github.euku.BtrfsRemoteBackup1"
OBJECT_PATH = "/io/github/euku/BtrfsRemoteBackup1"
INTERFACE = "io.github.euku.BtrfsRemoteBackup1"


def remember_caller(message) -> None:
    """Bus message handler: record who is calling, for the polkit check.

    dbus-fast runs message handlers before it dispatches a method call, in
    the same context; the method (or the task created for an async one)
    therefore sees the sender in :data:`CALLER`.  Returns ``None`` so the
    call is still dispatched normally.
    """
    if message.message_type == MessageType.METHOD_CALL:
        CALLER.set(message.sender if message.path == OBJECT_PATH else None)


def _on_loop_thread(loop: asyncio.AbstractEventLoop) -> bool:
    try:
        return asyncio.get_running_loop() is loop
    except RuntimeError:
        return False


class RemoteBackupInterface(ServiceInterface):
    """The daemon's public D-Bus API."""

    def __init__(
        self,
        manager: JobManager,
        authorizer: PolkitAuthorizer,
        restore: RestoreService | None = None,
    ) -> None:
        super().__init__(INTERFACE)
        self.api = BackupApi(manager, authorizer, restore)
        self.manager = manager
        # The manager publishes from its worker threads, but dbus-fast is not
        # thread-safe: emitting from a worker corrupts the bus connection and
        # the daemon silently drops off the bus.  Hop onto the loop instead.
        try:
            self._loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:  # constructed outside a loop (tests)
            self._loop = None
        manager.add_listener(self._on_status)

    # ---- signals ---------------------------------------------------------

    def _on_status(self, status: Status) -> None:
        # Capture the values now; the worker keeps mutating ``status``.
        state = status.state.value
        progress = status.progress
        loop = self._loop
        if loop is None or _on_loop_thread(loop):
            self._emit_status(state, progress)
        elif not loop.is_closed():
            loop.call_soon_threadsafe(self._emit_status, state, progress)

    def _emit_status(self, state: str, progress: Progress) -> None:
        try:
            self.emit_properties_changed({"Status": state})
            self.StatusChanged(state)
            self._emit_progress(progress)
        except Exception:  # noqa: BLE001 - a lost signal must not kill the loop
            log.exception("could not emit status signals")

    def _emit_progress(self, progress: Progress) -> None:
        if progress.stage:
            self.ProgressChanged(
                progress.source,
                progress.stage,
                progress.message,
                progress.current,
                progress.total,
                progress.bytes_sent,
                int(progress.speed_bps),
                int(progress.elapsed),
            )

    @signal()
    def StatusChanged(self, state: s) -> s:  # noqa: F821, N802
        return state

    @signal()
    def ProgressChanged(  # noqa: N802
        self,
        source: s,
        stage: s,
        message: s,
        current: x,
        total: x,
        bytes_sent: x,
        speed_bps: x,
        elapsed: x,  # noqa: F821
    ) -> sssxxxxx:  # noqa: F821
        return [source, stage, message, current, total, bytes_sent, speed_bps, elapsed]

    @signal()
    def BackupFinished(self, status: s, summary: s) -> ss:  # noqa: F821, N802
        return [status, summary]

    # ---- properties ------------------------------------------------------

    @dbus_property(access=PropertyAccess.READ)
    def Status(self) -> s:  # noqa: F821, N802
        return self.api.status_value()

    @dbus_property(access=PropertyAccess.READ)
    def LastSuccess(self) -> s:  # noqa: F821, N802
        return self.api.last_success()

    @dbus_property(access=PropertyAccess.READ)
    def LastError(self) -> s:  # noqa: F821, N802
        return self.api.last_error()

    @dbus_property(access=PropertyAccess.READ)
    def Sources(self) -> "as":  # noqa: F821, N802
        return self.api.sources()

    # ---- methods ---------------------------------------------------------

    @method()
    def GetStatus(self) -> "a{ss}":  # noqa: F821, N802
        return self.api.get_status()

    @method()
    async def StartBackup(self, sources: "as", full: b) -> b:  # noqa: F821, N802
        return await self.api.start_backup(list(sources), full)

    @method()
    async def StartScheduledBackup(self, ignore_conditions: b = False) -> b:  # noqa: F821, N802
        return await self.api.start_scheduled_backup(ignore_conditions)

    @method()
    async def CancelBackup(self) -> b:  # noqa: F821, N802
        return await self.api.cancel_backup()

    @method()
    async def PauseTransfer(self) -> b:  # noqa: F821, N802
        return await self.api.pause_transfer()

    @method()
    async def ResumeTransfer(self) -> b:  # noqa: F821, N802
        return await self.api.resume_transfer()

    @method()
    async def Pause(self, minutes: i) -> b:  # noqa: F821, N802
        return await self.api.pause(minutes)

    @method()
    async def Resume(self) -> b:  # noqa: F821, N802
        return await self.api.resume()

    @method()
    def ListSnapshots(self, source: s) -> "aa{ss}":  # noqa: F821, N802
        return self.api.list_snapshots(source)

    @method()
    async def ListAllSnapshots(self) -> "aa{ss}":  # noqa: F821, N802
        return await self.api.list_all_snapshots()

    @method()
    def ListRuns(self, limit: i) -> "aa{ss}":  # noqa: F821, N802
        return self.api.list_runs(limit)

    @method()
    async def BrowseSnapshot(self, source: s, name: s, subpath: s) -> "aa{ss}":  # noqa: F821, N802
        return await self.api.browse(source, name, subpath)

    @method()
    async def RestorePaths(  # noqa: N802
        self, source: s, name: s, paths: "as", target: s, overwrite: b  # noqa: F821
    ) -> s:  # noqa: F821
        return await self.api.restore_paths(source, name, list(paths), target, overwrite)

    @method()
    async def RestoreSubvolume(self, source: s, name: s) -> s:  # noqa: F821, N802
        return await self.api.restore_subvolume(source, name)

    @method()
    def GetConfig(self) -> "a{ss}":  # noqa: F821, N802
        return self.api.get_config()

    @method()
    async def GetConfigFile(self) -> s:  # noqa: F821, N802
        return await self.api.get_config_file()

    @method()
    async def SetRetention(  # noqa: N802
        self,
        keep_all_hours: i,
        keep_hourly: i,
        keep_daily: i,
        keep_weekly: i,
        keep_monthly: i,
        keep_yearly: i,
        keep_local_snapshots: i,
    ) -> b:  # noqa: F821
        return await self.api.set_retention(
            keep_all_hours,
            keep_hourly,
            keep_daily,
            keep_weekly,
            keep_monthly,
            keep_yearly,
            keep_local_snapshots,
        )

    @method()
    async def SetSchedule(self, mode: s, custom: s) -> b:  # noqa: F821, N802
        return await self.api.set_schedule(mode, custom)
