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
from pathlib import Path

from ..config import DEFAULT_CONFIG_PATH
from ..i18n import _, language_from_config_file, localized, setup_i18n
from ..journal import setup_logging
from .client import DBusBackupClient
from .presenter import build_menu, build_view, full_send_sources

log = logging.getLogger(__name__)

APP_NAME = "btrfs-remote-backup"
APP_DISPLAY_NAME = "Btrfs Remote Backup"
FOLLOW_POLL_SECONDS = 2.0
#: How often the tooltip and menu are re-rendered from the last status, so
#: relative times ("Last backup: 5 minutes ago") age without a status signal.
RERENDER_INTERVAL_MS = 30_000


def name_application(app: object) -> None:
    app.setApplicationName(APP_NAME)
    app.setApplicationDisplayName(APP_DISPLAY_NAME)
    app.setDesktopFileName("io.github.euku.BtrfsRemoteBackup")


class TrayApplet:
    """Owns the tray icon and wires menu actions to the daemon."""

    def __init__(self, client: DBusBackupClient, app: object | None = None) -> None:
        from PyQt6.QtCore import QTimer
        from PyQt6.QtGui import QIcon
        from PyQt6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

        self._QIcon = QIcon
        self._QMenu = QMenu

        self.client = client
        self.app = app or QApplication.instance() or QApplication(sys.argv)
        name_application(self.app)
        self.app.setQuitOnLastWindowClosed(False)

        self.tray = QSystemTrayIcon()
        self.tray.setToolTip(APP_DISPLAY_NAME)
        self.menu = QMenu()
        self.tray.setContextMenu(self.menu)
        self.tray.activated.connect(self._on_activated)

        self._status: dict[str, str] = {"state": "idle"}
        self._windows: dict[str, object] = {}
        self._needs_full_send: bool = False
        self._follow_task: asyncio.Task | None = None

        # Every progress update also arrives as StatusChanged, so one refresh
        # per status signal is enough.  The status window polls the daemon
        # itself for transfer figures.
        client.on_status_changed(lambda _state: self.schedule_refresh())

        # Relative times are computed at render time, so re-render from the
        # cached status now and then (no D-Bus call), and always just before
        # the menu opens.
        self.menu.aboutToShow.connect(lambda: self._rebuild_menu())
        self._clock = QTimer()
        self._clock.setInterval(RERENDER_INTERVAL_MS)
        self._clock.timeout.connect(self._on_clock)
        self._clock.start()

    # ---- rendering -------------------------------------------------------

    def render(self, now: datetime | None = None) -> None:
        view = build_view(self._status, now)
        self.tray.setIcon(self._QIcon.fromTheme(view.icon))
        self.tray.setToolTip(view.tooltip)
        self._rebuild_menu(now)

    def _on_clock(self) -> None:
        view = build_view(self._status)
        self.tray.setIcon(self._QIcon.fromTheme(view.icon))
        self.tray.setToolTip(view.tooltip)
        # Clearing an open menu would close it; aboutToShow catches up.
        if not self.menu.isVisible():
            self._rebuild_menu()

    def _rebuild_menu(self, now: datetime | None = None) -> None:
        model = build_menu(self._status, now)
        self._needs_full_send = model.needs_full_send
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
            self._status = {"state": "error", "last_error": localized(exc)}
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

    def _confirm_full_send(self, reason: str) -> bool:
        """Ask the user to confirm a full send; returns True if they agreed.

        Must run on the GUI thread: Qt widgets cannot be created elsewhere.
        """
        from PyQt6.QtWidgets import QMessageBox

        sources = full_send_sources(reason)
        box = QMessageBox()
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(_("Full send required"))
        box.setText(
            _("There is no common snapshot to send incrementally from, so the "
            "entire subvolume must be sent. This can take a long time and use "
            "a lot of network bandwidth.\n\nStart a full backup now?")
        )
        if sources:
            box.setInformativeText(_("Sources: {sources}").format(sources=", ".join(sources)))
        box.setDetailedText(reason)
        full_btn = box.addButton(_("Start Full Backup"), QMessageBox.ButtonRole.AcceptRole)
        box.addButton(_("Cancel"), QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(full_btn)
        box.exec()
        return box.clickedButton() is full_btn

    def _connection_help(self) -> str:
        from ..core.sysd import daemon_diagnostic
        help_text = (
            _("The btrfs-remote-backup daemon is not running or not reachable.")
            + "\n\n"
            + _("Try starting it:")
            + "\n"
            "  sudo systemctl restart btrfs-remote-backup-daemon\n"
            "  sudo systemctl enable btrfs-remote-backup-daemon\n"
            "  systemctl status btrfs-remote-backup-daemon\n"
        )
        try:
            diag = daemon_diagnostic()
            if diag:
                log.warning("daemon diagnostics:\n%s", diag)
                help_text += "\n" + _("Diagnostics:") + "\n" + diag
        except Exception as diag_exc:  # noqa: BLE001
            help_text += "\n" + _("(could not collect diagnostics: {error})").format(
                error=diag_exc
            )
        return help_text

    async def _start_backup(
        self, sources: list[str] | None = None, full: bool = False
    ) -> None:
        if not self.client.connected:
            try:
                await self.client.connect()
            except Exception as exc:  # noqa: BLE001
                log.warning("could not connect to daemon: %s", exc)
                self.notify(_("Could not start backup"), self._connection_help(), error=True)
                return

        if not full:
            # A previous run may still be waiting for the full-send decision;
            # ask now instead of starting a run that is bound to stop again.
            try:
                self._status = await self.client.get_status()
            except Exception as exc:  # noqa: BLE001
                log.warning("could not read status: %s", exc)
            pending = await self._full_send_to_ask(self._status)
            if pending:
                self._ask_full_send(pending, self._status.get("last_error", ""))
                return

        started = False
        try:
            started = await self.client.start_backup(sources or [], full)
            if not started:
                self.notify(
                    _("Backup in progress"),
                    _("A backup run is already in progress."),
                    error=False,
                )
        except Exception as exc:  # noqa: BLE001
            message = localized(exc)
            if "not connected" in str(exc).lower():
                message = self._connection_help()
            self.notify(_("Could not start backup"), message, error=True)
        await self.refresh()
        if started and (self._follow_task is None or self._follow_task.done()):
            self._follow_task = asyncio.get_running_loop().create_task(self._follow_run())

    async def _full_send_to_ask(self, status: dict[str, str]) -> list[str]:
        """Sources whose full send the user must decide on (``ask`` policy)."""
        if status.get("state") not in ("needs-attention", "error"):
            return []
        sources = full_send_sources(status.get("last_error", ""))
        if not sources:
            return []
        try:
            mode = (await self.client.get_config()).get("allow_full_send", "ask")
        except Exception as exc:  # noqa: BLE001
            log.warning("could not read the full-send policy: %s", exc)
            mode = "ask"
        return sources if mode == "ask" else []

    async def _follow_run(self) -> None:
        """Watch a run the user started, then ask about a full send if needed.

        Polls rather than relying only on signals, so a lost signal cannot
        leave the view stuck on "running".
        """
        status: dict[str, str] = {}
        while True:
            await asyncio.sleep(FOLLOW_POLL_SECONDS)
            try:
                status = await self.client.get_status()
            except Exception as exc:  # noqa: BLE001
                log.warning("lost the backup service while following a run: %s", exc)
                await self.refresh()
                return
            if status.get("state") != "running":
                break
        await self.refresh()
        window = self._windows.get("status")
        if window is not None:
            try:
                await window.reload()
            except Exception:  # noqa: BLE001
                log.exception("status window reload failed")
        pending = await self._full_send_to_ask(status)
        if pending:
            self._ask_full_send(pending, status.get("last_error", ""))

    def _ask_full_send(self, sources: list[str], reason: str) -> None:
        """Ask about a full send, and start one for ``sources`` on "yes".

        The modal dialog runs a nested Qt loop, which must not happen inside
        a running asyncio task (other tasks would be entered re-entrantly),
        so it is shown from a plain loop callback instead.
        """
        loop = asyncio.get_running_loop()

        def prompt() -> None:
            if self._confirm_full_send(reason):
                loop.create_task(self._start_backup(sources, full=True))

        loop.call_soon(prompt)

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
            window = SettingsWindow(self.client, on_language_changed=self.apply_language)
            self._windows["settings"] = window
        window.show()
        window.raise_()

    def apply_language(self, language: str) -> None:
        """Switch to ``language`` (a ``language`` setting, e.g. ``auto``).

        The menu is rebuilt at once.  Hidden windows are dropped so they are
        built in the new language when opened next; visible ones stay as they
        are rather than vanishing under the user.
        """
        setup_i18n(language)
        for name, window in list(self._windows.items()):
            widget = getattr(window, "widget", window)
            try:
                visible = bool(widget.isVisible())
            except Exception:  # noqa: BLE001 - already deleted by Qt
                visible = False
            if not visible:
                timer = getattr(window, "_timer", None)
                if timer is not None:
                    timer.stop()
                del self._windows[name]
        self.render()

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
    # The Dolphin service menu: open only the restore browser at PATH.
    parser.add_argument("--restore", metavar="PATH")
    args = parser.parse_args(argv)
    # Started from the desktop, stderr is usually discarded; the journal keeps
    # the tray's log: journalctl -t btrfs-remote-backup-tray
    setup_logging(
        "btrfs-remote-backup-tray",
        console_level=logging.DEBUG if args.verbose else logging.INFO,
        journal_level=logging.DEBUG if args.verbose else logging.INFO,
    )
    # A readable configuration gives the language at once; otherwise the
    # locale is used until the daemon has told us the setting (_startup).
    setup_i18n(language_from_config_file(DEFAULT_CONFIG_PATH))

    try:
        from PyQt6.QtWidgets import QApplication
    except ImportError:
        print(_("PyQt6 is required for the tray applet"), file=sys.stderr)
        return 1

    app = QApplication(sys.argv)
    client = DBusBackupClient(use_session_bus=args.session_bus)

    try:
        import qasync
    except ImportError:
        qasync = None

    if args.restore is not None:
        return _run_restore(app, client, args.restore, qasync)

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


async def _connect(client: DBusBackupClient) -> Exception | None:
    """Connect and adopt the configured language; the error, if any."""
    try:
        await client.connect()
    except Exception as exc:  # noqa: BLE001
        log.error("cannot reach the backup service: %s", exc)
        return exc
    try:
        language = (await client.get_config()).get("language")
    except Exception as exc:  # noqa: BLE001 - keep the language chosen so far
        log.warning("could not read the language setting: %s", exc)
    else:
        if language:
            setup_i18n(language)
    return None


async def _startup(client: DBusBackupClient, applet: TrayApplet) -> None:
    await _connect(client)
    applet.show()
    await applet.refresh()


def _run_restore(app: object, client: DBusBackupClient, path: str, qasync: object) -> int:
    """Run as a plain restore browser window, without a tray icon.

    The tray autostarts on its own; a second icon per Dolphin click would be
    wrong.  The process ends with the window.
    """
    name_application(app)
    app.setQuitOnLastWindowClosed(True)
    windows: list[object] = []
    if qasync is not None:
        loop = qasync.QEventLoop(app)
        asyncio.set_event_loop(loop)
        with loop:
            loop.create_task(_open_restore(client, path, windows))
            loop.run_forever()
        return 0

    from PyQt6.QtCore import QTimer

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    loop.run_until_complete(_open_restore(client, path, windows))
    timer = QTimer()
    timer.timeout.connect(lambda: loop.run_until_complete(asyncio.sleep(0)))
    timer.start(50)
    return app.exec()


async def _open_restore(client: DBusBackupClient, path: str, windows: list[object]) -> None:
    """Open the restore browser at the backed-up copy of ``path``.

    The window always opens, whatever went wrong, and any problem is shown
    on top of it: a message box shown first would be the last window when
    it closes, and end the process before the browser appeared.
    """
    from PyQt6.QtWidgets import QMessageBox

    from .config_source import load_current_config
    from .restore_browser import RestoreBrowser, restore_location

    problem = ""
    location: tuple[str, str, str] | None = None
    error = await _connect(client)
    if error is not None:
        problem = _("Cannot reach the backup service: {error}").format(error=localized(error))
    else:
        try:
            config = await load_current_config(client)
        except FileNotFoundError:
            problem = _("Backups are not set up yet.")
        except Exception as exc:  # noqa: BLE001 - shown to the user
            log.warning("could not read the configuration: %s", exc)
            problem = localized(exc)
        else:
            try:
                location = restore_location(
                    Path(path), [(source.name, source.subvolume) for source in config.sources]
                )
            except OSError as exc:  # unreadable folder, symlink loop
                log.warning("cannot locate %s: %s", path, exc)
                problem = str(exc)
            else:
                if location is None:
                    problem = _("{path} is not in a folder that is backed up.").format(
                        path=path
                    )
    browser = RestoreBrowser(client, *(location or ()))
    windows.append(browser)
    browser.show()
    browser.raise_()
    if problem:
        # Not exec(): a nested event loop inside this task would stall the
        # browser's own loading tasks until the box is closed.
        box = QMessageBox(QMessageBox.Icon.Information, _("Restore Files"), problem,
                          QMessageBox.StandardButton.Ok, browser.widget)
        windows.append(box)
        box.open()


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
