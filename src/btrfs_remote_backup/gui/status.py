"""Status and overview window."""

from __future__ import annotations

import asyncio
import html as _html
import logging
from collections import deque
from typing import Any

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QTextEdit

from .client import DBusBackupClient
from .history import format_run, status_icon
from .presenter import build_view

log = logging.getLogger(__name__)


def run_check_command(timeout: float = 45.0) -> str:
    """Run ``btrfs-remote-backup check`` and return its combined output.

    The configuration is root-owned, so the command is run through the
    privileged helper of :mod:`.auth_helper` whenever possible (one polkit
    prompt per authorization window).  Without polkit the plain command is
    attempted and its output -- typically a permission error -- is shown
    instead.  Never raises; failures are rendered as text.
    """
    header = "$ sudo btrfs-remote-backup check"
    try:
        from .auth_helper import run_command_privileged

        returncode, output = run_command_privileged("check")
        body = output.strip() or "(no output)"
        return f"{header}\n{body}\n(exit code {returncode})"
    except Exception as exc:  # noqa: BLE001 - fall back to an unprivileged run
        log.debug("privileged check unavailable (%s); trying without elevation", exc)

    import shutil
    import subprocess
    import sys

    exe = shutil.which("btrfs-remote-backup")
    cmd = (
        [exe, "check"]
        if exe
        else [sys.executable, "-m", "btrfs_remote_backup.cli.main", "check"]
    )
    header = "$ " + " ".join(cmd)
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return f"{header}\n(timed out after {timeout:.0f} seconds)"
    except OSError as exc:
        return f"{header}\n(could not run: {exc})"
    parts = [part.strip() for part in (result.stdout, result.stderr) if part and part.strip()]
    body = "\n".join(parts) or "(no output)"
    return f"{header}\n{body}\n(exit code {result.returncode})"


def _html_escape(text: str) -> str:
    return _html.escape(text).replace("  ", "&nbsp; ").replace("\t", "&nbsp;&nbsp;&nbsp;&nbsp;")


def _format_bytes(n: int) -> str:
    value = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(value) < 1024 or unit == "TB":
            precision = 0 if unit == "B" or value >= 100 else 1
            return f"{value:.{precision}f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def _format_speed(bps: float) -> str:
    value = float(bps)
    if value < 1024:
        return f"{value:.0f} B/s"
    value /= 1024
    if value < 1024:
        return f"{value:.1f} KB/s"
    value /= 1024
    if value < 1024:
        return f"{value:.1f} MB/s"
    value /= 1024
    return f"{value:.2f} GB/s"


def _format_duration(seconds: float) -> str:
    seconds = int(max(seconds, 0))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:d}:{m:02d}:{s:02d}"
    return f"{m:d}:{s:02d}"


class SpeedChart:
    """A tiny QWidget that draws a 60-second sparkline of transfer speed."""

    def __init__(self) -> None:
        from PyQt6.QtCore import QPointF
        from PyQt6.QtGui import QColor, QPainter, QPalette
        from PyQt6.QtWidgets import QWidget

        self._QPointF = QPointF
        self._history: deque[tuple[float, float]] = deque(maxlen=60)
        self._max_bps: float = 1.0
        outer = self

        class _ChartWidget(QWidget):
            def __init__(self) -> None:
                super().__init__()
                self.setMinimumHeight(60)

            def paintEvent(self, event):  # noqa: N802
                painter = QPainter(self)
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                outer._paint(painter, self.width(), self.height())

        self._widget = _ChartWidget()
        palette = self._widget.palette()
        self._bg = palette.color(QPalette.ColorRole.Base)
        self._fg = QColor(52, 128, 235)
        self._grid = QColor(120, 120, 120, 80)

    def _paint(self, painter, w: int, h: int) -> None:
        from PyQt6.QtGui import QPen

        QPointF = self._QPointF

        painter.fillRect(0, 0, w, h, self._bg)
        pen = QPen(self._grid)
        pen.setWidth(1)
        painter.setPen(pen)
        for frac in (0.25, 0.5, 0.75):
            y = int(h * frac)
            painter.drawLine(0, y, w, y)
        if not self._history:
            return
        pen = QPen(self._fg)
        pen.setWidth(2)
        painter.setPen(pen)
        n = len(self._history)
        points: list[QPointF] = []
        for i, (_t, bps) in enumerate(self._history):
            frac_x = i / max(n - 1, 1) if n > 1 else 1.0
            x = int(w * frac_x)
            y = int(h - (bps / self._max_bps) * (h - 4) - 2)
            y = max(2, min(h - 2, y))
            points.append(QPointF(float(x), float(y)))
        for i in range(1, len(points)):
            painter.drawLine(points[i - 1], points[i])

    def set_history(self, history: list[tuple[float, float]]) -> None:
        self._history = deque(history, maxlen=60)
        if self._history:
            peak = max(bps for _, bps in self._history)
            self._max_bps = max(peak * 1.2, 1.0)
        else:
            self._max_bps = 1.0
        self._widget.update()

    def qwidget(self):
        return self._widget


class StatusWindow:  # pragma: no cover - requires a display
    """Overview window showing current status, recent backups, and navigation."""

    def __init__(
        self,
        client: DBusBackupClient,
        applet: Any | None = None,
        progress: dict | None = None,
    ) -> None:
        from PyQt6.QtWidgets import (
            QGroupBox,
            QHBoxLayout,
            QHeaderView,
            QLabel,
            QProgressBar,
            QPushButton,
            QTableWidget,
            QVBoxLayout,
            QWidget,
        )

        self.client = client
        self.applet = applet
        self._progress = progress
        self._last_check_output: str = ""
        self._setup_wizard_auto_launched = False

        self.widget = QWidget()
        self.widget.setWindowTitle("Btrfs Remote Backup — Status & Overview")
        self.widget.resize(760, 660)

        # Status Summary Box
        self.status_box = QGroupBox("Current Status")
        status_layout = QVBoxLayout(self.status_box)

        self.lbl_title = QLabel("Initializing...")
        self.lbl_title.setStyleSheet("font-size: 14pt; font-weight: bold;")
        self.lbl_detail = QLabel()
        self.lbl_detail.setWordWrap(True)
        self.lbl_detail.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.lbl_destination = QLabel()
        self.lbl_destination.setWordWrap(True)
        self.lbl_destination.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )

        # Daemon connection warning banner (hidden when healthy).  Use a
        # read-only QTextEdit so the commands are selectable/copyable.
        from PyQt6.QtGui import QFont, QTextOption

        self.lbl_daemon_warning = QTextEdit()
        self.lbl_daemon_warning.setReadOnly(True)
        self.lbl_daemon_warning.setWordWrapMode(QTextOption.WrapMode.WordWrap)
        mono = QFont("monospace")
        mono.setPointSizeF(mono.pointSizeF() - 0.5)
        self.lbl_daemon_warning.setFont(mono)
        self.lbl_daemon_warning.setMinimumHeight(80)
        self.lbl_daemon_warning.setStyleSheet(
            "QTextEdit { color: #b00020; background: #fce8ea; "
            "border: 1px solid #b00020; border-radius: 4px; padding: 6px; }"
        )
        self.lbl_daemon_warning.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.TextSelectableByKeyboard
        )
        self.lbl_daemon_warning.setVisible(False)

        # Transfer progress row
        self.progress_box = QGroupBox("Transfer Progress")
        progress_layout = QVBoxLayout(self.progress_box)
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 0)  # busy by default
        self.progress_bar.setVisible(False)

        self.lbl_progress = QLabel()
        self.lbl_progress.setWordWrap(True)
        self.lbl_progress.setVisible(False)

        # Stats row: sent, speed, elapsed/ETA
        stats_layout = QHBoxLayout()
        self.lbl_sent = QLabel("—")
        self.lbl_speed = QLabel("—")
        self.lbl_elapsed = QLabel("—")
        for lbl in (self.lbl_sent, self.lbl_speed, self.lbl_elapsed):
            lbl.setStyleSheet("font-weight: bold;")
        stats_layout.addWidget(QLabel("Sent:"))
        stats_layout.addWidget(self.lbl_sent)
        stats_layout.addSpacing(20)
        stats_layout.addWidget(QLabel("Speed:"))
        stats_layout.addWidget(self.lbl_speed)
        stats_layout.addSpacing(20)
        stats_layout.addWidget(QLabel("Elapsed:"))
        stats_layout.addWidget(self.lbl_elapsed)
        stats_layout.addStretch()

        # Speed chart
        self.speed_chart = SpeedChart()
        chart_box = QVBoxLayout()
        chart_caption = QLabel("Speed (last 60 seconds):")
        chart_box.addWidget(chart_caption)
        chart_box.addWidget(self.speed_chart.qwidget())

        progress_layout.addWidget(self.progress_bar)
        progress_layout.addWidget(self.lbl_progress)
        progress_layout.addLayout(stats_layout)
        progress_layout.addLayout(chart_box)
        self.progress_box.setVisible(False)

        status_layout.addWidget(self.lbl_title)
        status_layout.addWidget(self.lbl_detail)
        status_layout.addWidget(self.lbl_daemon_warning)
        status_layout.addWidget(self.lbl_destination)
        status_layout.addWidget(self.progress_box)

        # Quick Actions Layout
        btn_layout = QHBoxLayout()
        self.btn_backup = QPushButton("Back Up Now")
        self.btn_cancel = QPushButton("Cancel Backup")
        self.btn_pause = QPushButton("Pause")
        self.btn_resume = QPushButton("Resume")
        self.btn_refresh = QPushButton("Refresh")
        self.btn_start_service = QPushButton("Start Backup Service")

        btn_layout.addWidget(self.btn_backup)
        btn_layout.addWidget(self.btn_cancel)
        btn_layout.addWidget(self.btn_pause)
        btn_layout.addWidget(self.btn_resume)
        btn_layout.addWidget(self.btn_refresh)
        btn_layout.addWidget(self.btn_start_service)
        btn_layout.addStretch()

        status_layout.addLayout(btn_layout)

        # Recent Backups Box
        history_box = QGroupBox("Recent Backups")
        history_layout = QVBoxLayout(history_box)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["When", "Source", "Status", "Detail"])
        self.table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Interactive
        )
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)

        history_layout.addWidget(self.table)

        # Navigation / Window Links
        nav_box = QGroupBox("Actions & Tools")
        nav_layout = QHBoxLayout(nav_box)

        self.btn_nav_restore = QPushButton("Restore Files…")
        self.btn_nav_history = QPushButton("Snapshot History…")
        self.btn_nav_settings = QPushButton("Settings…")

        nav_layout.addWidget(self.btn_nav_restore)
        nav_layout.addWidget(self.btn_nav_history)
        nav_layout.addWidget(self.btn_nav_settings)

        # Main Layout
        main_layout = QVBoxLayout(self.widget)
        main_layout.addWidget(self.status_box)
        main_layout.addWidget(history_box, 1)
        main_layout.addWidget(nav_box)

        # Connect button signals
        self.btn_backup.clicked.connect(self._on_backup)
        self.btn_cancel.clicked.connect(self._on_cancel)
        self.btn_pause.clicked.connect(self._on_pause)
        self.btn_resume.clicked.connect(self._on_resume)
        self.btn_refresh.clicked.connect(self._on_refresh)
        self.btn_start_service.clicked.connect(self._on_start_service)

        self.btn_nav_restore.clicked.connect(self._on_nav_restore)
        self.btn_nav_history.clicked.connect(self._on_nav_history)
        self.btn_nav_settings.clicked.connect(self._on_nav_settings)

        asyncio.get_event_loop().create_task(self.reload())

    def _set_warning_html(self, html: str) -> None:
        self.lbl_daemon_warning.setHtml(html)
        self.lbl_daemon_warning.setVisible(True)
        self._fit_warning_height()
        try:
            from PyQt6.QtGui import QTextCursor

            cursor = self.lbl_daemon_warning.textCursor()
            cursor.movePosition(QTextCursor.MoveOperation.Start)
            self.lbl_daemon_warning.setTextCursor(cursor)
        except Exception:  # noqa: BLE001
            pass

    def _fit_warning_height(self) -> None:
        """Grow the warning area vertically so the whole report fits."""
        doc = self.lbl_daemon_warning.document()
        doc.setTextWidth(max(self.lbl_daemon_warning.viewport().width(), 360))
        needed = int(doc.size().height()) + 24
        self.lbl_daemon_warning.setFixedHeight(max(120, min(needed, 520)))

    def show(self) -> None:
        self.widget.show()
        asyncio.get_event_loop().create_task(self.reload())

    def raise_(self) -> None:
        self.widget.raise_()
        self.widget.activateWindow()

    async def reload(self) -> None:
        await self._reload_status()
        await self._reload_runs()

    RECOVERY_HINT = (
        "Try these commands in a terminal:\n"
        "  sudo systemctl start btrfs-remote-backup-daemon\n"
        "  sudo systemctl enable --now btrfs-remote-backup-daemon\n"
        "  systemctl status btrfs-remote-backup-daemon\n"
    )

    def _daemon_unreachable_message(self, err: str, check_output: str) -> str:
        """Build the full message shown when the daemon D-Bus API is
        unreachable.  ``check_output`` is the live output of
        `btrfs-remote-backup check` -- a current report of the configuration,
        the destination reachability and daemon health -- rather than a stale
        block of journal lines."""
        return (
            "The btrfs-remote-backup daemon is not running or not reachable.\n"
            "Backups (scheduled or manual) will not run until it is started.\n\n"
            + self.RECOVERY_HINT
            + "\n\nbtrfs-remote-backup check:\n"
            + check_output
            + (f"\n\nD-Bus error: {err}" if err and "not connected" not in err.lower() else "")
        )

    async def _daemon_unreachable_full_message(self, err: str) -> str:
        check_output = await asyncio.to_thread(run_check_command)
        self._last_check_output = check_output
        log.warning("daemon unreachable; btrfs-remote-backup check reported:\n%s", check_output)
        return self._daemon_unreachable_message(err, check_output)

    def _maybe_auto_setup_wizard(self, hint: str = "") -> None:
        """Start the remote setup wizard when the report shows the remote
        setup is missing or broken.

        Any error that makes clear the connection and the remote setup are
        not in place -- an invalid destination configuration, a failing
        destination connection, a missing configuration file -- launches the
        guided remote setup wizard automatically instead of leaving the user
        with a dead end.
        """
        from .remote_setup import (
            RemoteSetupWizard,
            save_setup_result,
            shows_remote_setup_needed,
        )

        if self._setup_wizard_auto_launched:
            return
        if not (
            shows_remote_setup_needed(self._last_check_output)
            or shows_remote_setup_needed(hint)
        ):
            return
        self._setup_wizard_auto_launched = True
        wizard = RemoteSetupWizard(parent=self.widget)
        if wizard.exec() and wizard.result:
            try:
                save_setup_result(wizard.result, wizard.retention)
            except Exception as exc:  # noqa: BLE001
                log.error("could not save the remote setup result: %s", exc)
        asyncio.get_event_loop().create_task(self.reload())

    async def _reload_status(self) -> None:
        connection_error: str | None = None
        if not self.client.connected:
            try:
                await self.client.connect()
            except Exception as exc:  # noqa: BLE001
                log.debug("reconnection attempt failed: %s", exc)

        try:
            status = await self.client.get_status()
        except Exception as exc:  # noqa: BLE001
            log.error("could not load status in status window: %s", exc)
            err = str(exc)
            status = {"state": "error", "last_error": err}
            if "not connected" in err.lower() or self.client.connected is False:
                connection_error = await self._daemon_unreachable_full_message(err)
            else:
                connection_error = err

        view = build_view(status)
        self.lbl_title.setText(view.title)
        self.lbl_detail.setText(view.tooltip)
        self.lbl_destination.setText(view.destination_info)
        self.lbl_destination.setVisible(bool(view.destination_info))

        has_error = False
        if connection_error:
            has_error = True
            self._set_warning_html(
                "<b>Backup service unreachable</b><br><br>"
                + _html_escape(connection_error).replace("\n", "<br>")
            )
            self._maybe_auto_setup_wizard(connection_error)
        else:
            state = status.get("state", "")
            dest_check = status.get("destination_check", "")
            dest_err = status.get("destination_error", "")
            last_error = status.get("last_error", "")
            if state == "error" and last_error:
                has_error = True
                first = last_error.splitlines()[0]
                self._set_warning_html(f"<b>Backup error</b><br>{_html_escape(first)}")
                self._maybe_auto_setup_wizard(last_error)
            elif dest_check == "failed" and dest_err:
                has_error = True
                self._set_warning_html(
                    "<b>Destination check failed</b><br>"
                    + _html_escape(dest_err.splitlines()[0])
                )
                self._maybe_auto_setup_wizard(dest_err)
            else:
                self.lbl_daemon_warning.setVisible(False)

        self.btn_backup.setVisible(view.can_backup and connection_error is None)
        self.btn_cancel.setVisible(view.can_cancel and connection_error is None)
        self.btn_pause.setVisible(
            not view.is_paused and not view.can_cancel and connection_error is None
        )
        self.btn_resume.setVisible(
            view.is_paused and not view.can_cancel and connection_error is None
        )
        self.btn_refresh.setVisible(has_error)
        self.btn_start_service.setVisible(connection_error is not None)

        # Show progress UI if a transfer is currently running.
        is_running = status.get("state") == "running" and connection_error is None
        if is_running:
            p = self._progress if self._progress else {}
            self.update_progress(p, force_show=True)
        else:
            self.progress_box.setVisible(False)

    def update_progress(self, p: dict, *, force_show: bool = False) -> None:
        stage = p.get("stage", "")
        if not stage and not force_show:
            self.progress_box.setVisible(False)
            return
        self.progress_box.setVisible(True)
        source = p.get("source", "")
        message = p.get("message", "")
        bytes_sent = int(p.get("bytes_sent", 0) or 0)
        speed_bps = int(p.get("speed_bps", 0) or 0)
        elapsed = float(p.get("elapsed", 0) or 0)

        self.progress_bar.setVisible(True)
        self.progress_bar.setRange(0, 0)  # indeterminate (btrfs has no total)
        self.lbl_progress.setVisible(True)
        title = f"Backing up {source}" if source else "Backing up"
        if message:
            title = f"{title} — {message}"
        self.lbl_progress.setText(title)

        self.lbl_sent.setText(_format_bytes(bytes_sent))
        self.lbl_speed.setText(_format_speed(speed_bps))
        self.lbl_elapsed.setText(_format_duration(elapsed))

        # Update chart.
        history = p.get("speed_history", [])
        self.speed_chart.set_history(list(history))

    async def _reload_runs(self) -> None:
        from PyQt6.QtGui import QIcon
        from PyQt6.QtWidgets import QTableWidgetItem

        try:
            runs = await self.client.list_runs(15)
        except Exception as exc:  # noqa: BLE001
            log.error("could not load runs in status window: %s", exc)
            return

        self.table.setRowCount(len(runs))
        for row, run in enumerate(runs):
            when, source, status_str, detail = format_run(run)
            status_item = QTableWidgetItem(status_str)
            status_item.setIcon(QIcon.fromTheme(status_icon(status_str)))
            for col, item in enumerate(
                [
                    QTableWidgetItem(when),
                    QTableWidgetItem(source),
                    status_item,
                    QTableWidgetItem(detail),
                ]
            ):
                self.table.setItem(row, col, item)

    def _on_backup(self) -> None:
        if self.applet:
            async def _do_backup():
                await self.applet._start_backup()
                await self.reload()
            asyncio.get_event_loop().create_task(_do_backup())

    def _on_cancel(self) -> None:
        if self.applet:
            self.applet.action_cancel()
            asyncio.get_event_loop().create_task(self.reload())

    def _on_pause(self) -> None:
        if self.applet:
            async def _do_pause():
                await self.applet._pause(60)
                await self.reload()
            asyncio.get_event_loop().create_task(_do_pause())

    def _on_resume(self) -> None:
        if self.applet:
            async def _do_resume():
                await self.applet._resume()
                await self.reload()
            asyncio.get_event_loop().create_task(_do_resume())

    def _on_refresh(self) -> None:
        asyncio.get_event_loop().create_task(self.reload())

    def _on_start_service(self) -> None:
        from .auth_helper import start_daemon_service_privileged

        async def _run_start():
            loop = asyncio.get_running_loop()
            try:
                await loop.run_in_executor(None, start_daemon_service_privileged)
            except Exception as exc:  # noqa: BLE001
                log.error("could not start backup service: %s", exc)

            # Poll for daemon connection up to 10 times (5 seconds total)
            for _ in range(10):
                await asyncio.sleep(0.5)
                try:
                    await self.client.connect()
                    if self.client.connected:
                        break
                except Exception:  # noqa: BLE001
                    pass

            await self.reload()

        asyncio.get_event_loop().create_task(_run_start())

    def _on_nav_restore(self) -> None:
        if self.applet:
            self.applet.action_restore()

    def _on_nav_history(self) -> None:
        if self.applet:
            self.applet.action_history()

    def _on_nav_settings(self) -> None:
        if self.applet:
            self.applet.action_settings()
