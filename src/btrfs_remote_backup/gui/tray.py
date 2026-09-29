"""KDE system tray applet.

A thin Qt view over :mod:`btrfs_remote_backup.gui.presenter`.  Native look and
feel is a hard requirement, so:

* icons come from the theme via ``QIcon.fromTheme`` -- no bundled pixmaps;
* no stylesheets and no hardcoded colours, so Breeze (or whatever the user
  picked) applies untouched;
* the tray item is a ``QSystemTrayIcon``, which Plasma surfaces through
  StatusNotifierItem -- the protocol KDE expects;
* notifications go through the desktop's notification service, so they appear
  in System Settings → Notifications like any other app.

Qt and asyncio are bridged with ``qasync`` when available, falling back to a
timer-driven poll so the applet still works without it.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from datetime import datetime

from .client import DBusBackupClient
from .presenter import build_menu, build_view

log = logging.getLogger(__name__)

APP_NAME = "btrfs-remote-backup"
APP_DISPLAY_NAME = "Btrfs Remote Backup"


class TrayApplet:
    """Owns the tray icon and wires menu actions to the daemon."""

    def __init__(self, client: DBusBackupClient, app: object | None = None) -> None:
        from PyQt6.QtGui import QIcon
        from PyQt6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

        self._QIcon = QIcon
        self._QMenu = QMenu

        self.client = client
        self.app = app or QApplication.instance() or QApplication(sys.argv)
        self.app.setApplicationName(APP_NAME)
        self.app.setApplicationDisplayName(APP_DISPLAY_NAME)
        self.app.setDesktopFileName("org.btrfs.RemoteBackup")
        self.app.setQuitOnLastWindowClosed(False)

        self.tray = QSystemTrayIcon()
        self.tray.setToolTip(APP_DISPLAY_NAME)
        self.menu = QMenu()
        self.tray.setContextMenu(self.menu)
        self.tray.activated.connect(self._on_activated)

        self._status: dict[str, str] = {"state": "idle"}
        self._windows: dict[str, object] = {}

        client.on_status_changed(lambda _state: self.schedule_refresh())
        client.on_progress_changed(lambda *_args: self.schedule_refresh())

    # ---- rendering -------------------------------------------------------

    def render(self, now: datetime | None = None) -> None:
        view = build_view(self._status, now)
        self.tray.setIcon(self._QIcon.fromTheme(view.icon))
        self.tray.setToolTip(view.tooltip)
        self._rebuild_menu(now)

    def _rebuild_menu(self, now: datetime | None = None) -> None:
        model = build_menu(self._status, now)
        self.menu.clear()
        handlers = {
            "status": self.action_status,
            "backup": self.action_backup,
            "cancel": self.action_cancel,
            "restore": self.action_restore,
            "history": self.action_history,
            "settings": self.action_settings,
            "pause": self.action_pause,
            "resume": self.action_resume,
            "quit": self.action_quit,
        }
        for action_id, label, enabled in model.entries():
            if action_id == "header":
                header = self.menu.addAction(label)
                header.setEnabled(False)
                self.menu.addSeparator()
                continue
            if action_id in ("settings", "quit"):
                self.menu.addSeparator()
            action = self.menu.addAction(label)
            action.setEnabled(enabled)
            handler = handlers.get(action_id)
            if handler is not None:
                action.triggered.connect(lambda _checked=False, h=handler: h())

    # ---- daemon interaction ---------------------------------------------

    async def refresh(self) -> None:
        try:
            self._status = await self.client.get_status()
        except Exception as exc:  # noqa: BLE001 - daemon may be restarting
            log.warning("could not read status: %s", exc)
            self._status = {"state": "error", "last_error": str(exc)}
        self.render()

    def schedule_refresh(self) -> None:
        try:
            asyncio.get_running_loop().create_task(self.refresh())
        except RuntimeError:  # pragma: no cover - no loop yet
            log.debug("no running loop; refresh skipped")

    def _run(self, coro) -> None:
        try:
            asyncio.get_running_loop().create_task(coro)
        except RuntimeError:  # pragma: no cover
            asyncio.run(coro)

    # ---- actions ---------------------------------------------------------

    def action_backup(self) -> None:
        self._run(self._start_backup())

    async def _start_backup(self) -> None:
        try:
            await self.client.start_backup([], False)
        except Exception as exc:  # noqa: BLE001
            self.notify("Could not start backup", str(exc), error=True)
        await self.refresh()

    def action_cancel(self) -> None:
        self._run(self._cancel())

    async def _cancel(self) -> None:
        await self.client.cancel_backup()
        await self.refresh()

    def action_pause(self) -> None:
        self._run(self._pause(60))

    async def _pause(self, minutes: int) -> None:
        await self.client.pause(minutes)
        await self.refresh()

    def action_resume(self) -> None:
        self._run(self._resume())

    async def _resume(self) -> None:
        await self.client.resume()
        await self.refresh()

    def action_status(self) -> None:
        from .status import StatusWindow

        window = self._windows.get("status")
        if window is None:
            window = StatusWindow(self.client, applet=self)
            self._windows["status"] = window
        window.show()
        window.raise_()

    def action_restore(self) -> None:
        from .restore_browser import RestoreBrowser

        window = self._windows.get("restore")
        if window is None:
            window = RestoreBrowser(self.client)
            self._windows["restore"] = window
        window.show()
        window.raise_()

    def action_history(self) -> None:
        from .history import HistoryWindow

        window = self._windows.get("history")
        if window is None:
            window = HistoryWindow(self.client)
            self._windows["history"] = window
        window.show()
        window.raise_()

    def action_settings(self) -> None:
        from .settings import SettingsWindow

        window = self._windows.get("settings")
        if window is None:
            window = SettingsWindow(self.client)
            self._windows["settings"] = window
        window.show()
        window.raise_()

    def action_quit(self) -> None:
        self.tray.hide()
        self.app.quit()

    def _on_activated(self, reason: object) -> None:
        from PyQt6.QtWidgets import QSystemTrayIcon

        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.action_status()

    def notify(self, summary: str, body: str = "", *, error: bool = False) -> None:
        from PyQt6.QtWidgets import QSystemTrayIcon

        icon = (
            QSystemTrayIcon.MessageIcon.Critical
            if error
            else QSystemTrayIcon.MessageIcon.Information
        )
        self.tray.showMessage(summary, body, icon)

    def show(self) -> None:
        self.render()
        self.tray.show()


def main(argv: list[str] | None = None) -> int:
    """Entry point for ``btrfs-remote-backup-tray``."""
    import argparse

    parser = argparse.ArgumentParser(prog="btrfs-remote-backup-tray")
    parser.add_argument("--session-bus", action="store_true")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO)

    try:
        from PyQt6.QtWidgets import QApplication
    except ImportError:
        print("PyQt6 is required for the tray applet", file=sys.stderr)
        return 1

    app = QApplication(sys.argv)
    client = DBusBackupClient(use_session_bus=args.session_bus)

    try:
        import qasync
    except ImportError:
        qasync = None

    if qasync is not None:
        loop = qasync.QEventLoop(app)
        asyncio.set_event_loop(loop)
        applet = TrayApplet(client, app)
        with loop:
            loop.create_task(_startup(client, applet))
            loop.run_forever()
        return 0

    # Without qasync, drive asyncio from a Qt timer.
    from PyQt6.QtCore import QTimer

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    applet = TrayApplet(client, app)
    loop.run_until_complete(_startup(client, applet))

    timer = QTimer()
    timer.timeout.connect(lambda: loop.run_until_complete(asyncio.sleep(0)))
    timer.start(50)

    refresher = QTimer()
    refresher.timeout.connect(lambda: loop.run_until_complete(applet.refresh()))
    refresher.start(10_000)
    return app.exec()


async def _startup(client: DBusBackupClient, applet: TrayApplet) -> None:
    try:
        await client.connect()
    except Exception as exc:  # noqa: BLE001
        log.error("cannot reach the backup service: %s", exc)
    applet.show()
    await applet.refresh()


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
