"""Status and overview window."""

from __future__ import annotations

import asyncio
import html as _html
import logging
import time
from typing import Any

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QTextEdit

from ..i18n import N_, _, localized
from .client import DBusBackupClient
from .history import format_run, status_icon, status_severity
from .presenter import build_view, schedule_warning, space_info, status_buttons
from .progress import (
    CHART_SECONDS,
    TransferMonitor,
    chart_title,
    progress_text,
    progress_title,
    remaining_text,
    speed_axis,
    stall_warning,
    time_axis,
)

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
        body = output.strip() or _("(no output)")
        return f"{header}\n{body}\n" + _("(exit code {code})").format(code=returncode)
    except Exception as exc:  # noqa: BLE001 - fall back to an unprivileged run
        log.debug("privileged check unavailable (%s); trying without elevation", exc)

    import shutil
    import subprocess
    import sys

    exe = shutil.which("btrfs-remote-backup")
    cmd = (
        [exe, "check"]
        if exe
        else [sys.executable, "-m", "btrfs_remote_backup.cli", "check"]
    )
    header = "$ " + " ".join(cmd)
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return f"{header}\n" + _("(timed out after {seconds} seconds)").format(
            seconds=f"{timeout:.0f}"
        )
    except OSError as exc:
        return f"{header}\n" + _("(could not run: {error})").format(error=exc)
    parts = [part.strip() for part in (result.stdout, result.stderr) if part and part.strip()]
    body = "\n".join(parts) or _("(no output)")
    return f"{header}\n{body}\n" + _("(exit code {code})").format(code=result.returncode)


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
    """A QWidget drawing transfer speed over the last 60 seconds, with axes."""

    def __init__(self) -> None:
        from PyQt6.QtWidgets import QWidget

        self._points: list[tuple[float, float]] = []
        outer = self

        class _ChartWidget(QWidget):
            def __init__(self) -> None:
                super().__init__()
                self.setMinimumHeight(150)

            def paintEvent(self, event):  # noqa: N802
                from PyQt6.QtGui import QPainter

                painter = QPainter(self)
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                outer._paint(painter, self, self.width(), self.height())

        self._widget = _ChartWidget()

    def _paint(self, painter, widget, w: int, h: int) -> None:  # pragma: no cover - display
        from PyQt6.QtCore import QPointF, QRectF, Qt
        from PyQt6.QtGui import QColor, QPalette, QPen

        palette = widget.palette()
        text_color = palette.color(QPalette.ColorRole.WindowText)
        grid_color = QColor(text_color)
        grid_color.setAlpha(50)
        line_color = palette.color(QPalette.ColorRole.Highlight)

        metrics = painter.fontMetrics()
        ticks = speed_axis(max((bps for _ago, bps in self._points), default=0.0))
        labels = [_format_speed(t) for t in ticks]
        left = max(metrics.horizontalAdvance(label) for label in labels) + 10
        right = metrics.horizontalAdvance("now") // 2 + 4
        top = metrics.height() // 2 + 2
        bottom = metrics.height() + 8
        plot_w = max(w - left - right, 10)
        plot_h = max(h - top - bottom, 10)

        painter.fillRect(0, 0, w, h, palette.color(QPalette.ColorRole.Base))

        def x_of(ago: float) -> float:
            return left + plot_w * (1 - min(max(ago, 0.0), CHART_SECONDS) / CHART_SECONDS)

        def y_of(bps: float) -> float:
            return top + plot_h - (bps / ticks[-1]) * plot_h

        # Y axis: grid lines and speed labels.
        for value, label in zip(ticks, labels, strict=True):
            y = y_of(value)
            painter.setPen(QPen(grid_color, 1))
            painter.drawLine(QPointF(left, y), QPointF(left + plot_w, y))
            painter.setPen(text_color)
            painter.drawText(
                QRectF(0, y - metrics.height() / 2, left - 6, metrics.height()),
                int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                label,
            )
        # X axis: one tick every 15 seconds, "now" at the right edge.
        for ago, label in time_axis():
            x = x_of(ago)
            painter.setPen(QPen(grid_color, 1))
            painter.drawLine(QPointF(x, top), QPointF(x, top + plot_h))
            painter.setPen(text_color)
            width = metrics.horizontalAdvance(label)
            painter.drawText(
                QRectF(x - width / 2 - 2, top + plot_h + 4, width + 4, metrics.height()),
                int(Qt.AlignmentFlag.AlignCenter),
                label,
            )
        painter.setPen(QPen(text_color, 1))
        painter.drawLine(QPointF(left, top), QPointF(left, top + plot_h))
        painter.drawLine(QPointF(left, top + plot_h), QPointF(left + plot_w, top + plot_h))

        if len(self._points) < 2:
            return
        pen = QPen(line_color, 2)
        painter.setPen(pen)
        points = [QPointF(x_of(ago), y_of(bps)) for ago, bps in self._points]
        for i in range(1, len(points)):
            painter.drawLine(points[i - 1], points[i])

    def set_points(self, points: list[tuple[float, float]]) -> None:
        """``(seconds_ago, bps)`` pairs, oldest first."""
        self._points = list(points)
        self._widget.update()

    def qwidget(self):
        return self._widget


#: How often the open status window asks the daemon for its state.
POLL_INTERVAL_MS = 1000
#: A status call slower than this counts as "service not responding".
POLL_TIMEOUT_SECONDS = 5.0
#: While unreachable, how often to try to reconnect.
RECONNECT_SECONDS = 10.0
#: Status fields whose change needs a full reload (banner, buttons, runs).
RELOAD_KEYS = (
    "state",
    "last_error",
    "last_success",
    "paused_until",
    "destination_check",
    "destination_error",
    "schedule_error",
    "transfer_paused",
    "source",
)


class StatusWindow:  # pragma: no cover - requires a display
    """Overview window showing current status, recent runs, and navigation."""

    def __init__(self, client: DBusBackupClient, applet: Any | None = None) -> None:
        from PyQt6.QtCore import QTimer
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

        from .window_state import remember_window

        self.client = client
        self.applet = applet
        self._last_check_output: str = ""
        self._setup_wizard_auto_launched = False

        # Liveness polling state.
        self._monitor = TransferMonitor()
        self._polling = False
        self._reloading = False
        self._reachable: bool | None = None
        self._last_key: tuple[str, ...] | None = None
        self._last_reconnect = 0.0

        self.widget = QWidget()
        self.widget.setWindowTitle(_("Btrfs Remote Backup — Status & Overview"))
        self.widget.resize(760, 700)

        # Status Summary Box
        self.status_box = QGroupBox(_("Current Status"))
        status_layout = QVBoxLayout(self.status_box)

        self.lbl_title = QLabel(_("Initializing..."))
        self.lbl_title.setStyleSheet("font-size: 14pt; font-weight: bold;")
        self.lbl_detail = QLabel()
        self.lbl_detail.setWordWrap(True)
        self.lbl_detail.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.lbl_destination = QLabel()
        self.lbl_destination.setWordWrap(True)
        self.lbl_destination.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.lbl_space = QLabel()
        self.lbl_space.setWordWrap(True)
        self.lbl_space.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)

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
        self.progress_box = QGroupBox(_("Transfer Progress"))
        progress_layout = QVBoxLayout(self.progress_box)
        self.progress_bar = QProgressBar()
        # Indeterminate until the daemon has estimated the stream size.
        self.progress_bar.setRange(0, 0)

        self.lbl_progress = QLabel()
        self.lbl_progress.setWordWrap(True)
        self.lbl_stall = QLabel()
        self.lbl_stall.setWordWrap(True)
        self.lbl_stall.setStyleSheet("color: #b00020;")
        self.lbl_stall.setVisible(False)

        # Stats row: sent, speed, disk write rate (local destinations), elapsed
        stats_layout = QHBoxLayout()
        self.lbl_sent = QLabel("—")
        self.lbl_speed = QLabel("—")
        self.lbl_disk = QLabel("—")
        self.lbl_elapsed = QLabel("—")
        self.lbl_share = QLabel("—")
        self.lbl_remaining = QLabel("—")
        for lbl in (
            self.lbl_sent,
            self.lbl_share,
            self.lbl_speed,
            self.lbl_disk,
            self.lbl_elapsed,
            self.lbl_remaining,
        ):
            lbl.setStyleSheet("font-weight: bold;")
        stats_layout.addWidget(QLabel(_("Sent:")))
        stats_layout.addWidget(self.lbl_sent)
        stats_layout.addSpacing(20)
        self.lbl_share_caption = QLabel(_("Progress:"))
        estimate_tip = _(
            "Estimated from a dry run of the same send without file data. "
            "The size is that of the uncompressed stream, so it can differ "
            "from what is sent over the network."
        )
        for lbl in (self.lbl_share_caption, self.lbl_share):
            lbl.setToolTip(estimate_tip)
        stats_layout.addWidget(self.lbl_share_caption)
        stats_layout.addWidget(self.lbl_share)
        stats_layout.addSpacing(20)
        stats_layout.addWidget(QLabel(_("Speed:")))
        stats_layout.addWidget(self.lbl_speed)
        stats_layout.addSpacing(20)
        self.lbl_disk_caption = QLabel(_("Written to disk:"))
        self.lbl_disk_caption.setToolTip(
            _(
                "What actually reaches the destination disk. The transfer speed "
                "jumps between bursts and 0 while the system's write cache fills "
                "and drains; this rate shows what the disk really writes."
            )
        )
        stats_layout.addWidget(self.lbl_disk_caption)
        stats_layout.addWidget(self.lbl_disk)
        stats_layout.addSpacing(20)
        stats_layout.addWidget(QLabel(_("Elapsed:")))
        stats_layout.addWidget(self.lbl_elapsed)
        stats_layout.addSpacing(20)
        self.lbl_remaining_caption = QLabel(_("Remaining:"))
        stats_layout.addWidget(self.lbl_remaining_caption)
        stats_layout.addWidget(self.lbl_remaining)
        stats_layout.addStretch()

        # Speed chart
        self.speed_chart = SpeedChart()
        chart_box = QVBoxLayout()
        self.lbl_chart = QLabel()
        chart_box.addWidget(self.lbl_chart)
        chart_box.addWidget(self.speed_chart.qwidget())

        progress_layout.addWidget(self.progress_bar)
        progress_layout.addWidget(self.lbl_progress)
        progress_layout.addWidget(self.lbl_stall)
        progress_layout.addLayout(stats_layout)
        progress_layout.addLayout(chart_box)
        self.progress_box.setVisible(False)

        status_layout.addWidget(self.lbl_title)
        status_layout.addWidget(self.lbl_detail)
        status_layout.addWidget(self.lbl_daemon_warning)
        status_layout.addWidget(self.lbl_destination)
        status_layout.addWidget(self.lbl_space)
        status_layout.addWidget(self.progress_box)

        # Quick Actions Layout.  While a backup runs, "pause" holds the
        # transfer; otherwise it suspends scheduled runs.
        btn_layout = QHBoxLayout()
        self.btn_backup = QPushButton(_("Back Up Now"))
        self.btn_cancel = QPushButton(_("Cancel Backup"))
        self.btn_pause_transfer = QPushButton(_("Pause Backup"))
        self.btn_resume_transfer = QPushButton(_("Resume Backup"))
        self.btn_pause = QPushButton(_("Pause Automatic Backups"))
        self.btn_resume = QPushButton(_("Resume Automatic Backups"))
        self.btn_refresh = QPushButton(_("Refresh"))
        self.btn_start_service = QPushButton(_("Start Backup Service"))
        self.btn_start_service.setToolTip(
            _("Restarts the backup service, which also recovers a service that "
            "is running but unreachable.")
        )

        for button in (
            self.btn_backup,
            self.btn_cancel,
            self.btn_pause_transfer,
            self.btn_resume_transfer,
            self.btn_pause,
            self.btn_resume,
            self.btn_refresh,
            self.btn_start_service,
        ):
            btn_layout.addWidget(button)
        btn_layout.addStretch()

        status_layout.addLayout(btn_layout)

        # Recent Backup Runs Box
        history_box = QGroupBox(_("Recent Backup Runs"))
        history_layout = QVBoxLayout(history_box)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(
            [_("When"), _("Source"), _("Status"), _("Transferred"), _("Duration"), _("Detail")]
        )
        self.table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Interactive
        )
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)

        history_layout.addWidget(self.table)

        # Navigation / Window Links
        nav_box = QGroupBox(_("Actions && Tools"))
        nav_layout = QHBoxLayout(nav_box)

        self.btn_nav_restore = QPushButton(_("Restore Files…"))
        self.btn_nav_history = QPushButton(_("Snapshot History…"))
        self.btn_nav_settings = QPushButton(_("Settings…"))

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
        self.btn_pause_transfer.clicked.connect(self._on_pause_transfer)
        self.btn_resume_transfer.clicked.connect(self._on_resume_transfer)
        self.btn_pause.clicked.connect(self._on_pause)
        self.btn_resume.clicked.connect(self._on_resume)
        self.btn_refresh.clicked.connect(self._on_refresh)
        self.btn_start_service.clicked.connect(self._on_start_service)

        self.btn_nav_restore.clicked.connect(self._on_nav_restore)
        self.btn_nav_history.clicked.connect(self._on_nav_history)
        self.btn_nav_settings.clicked.connect(self._on_nav_settings)

        remember_window(
            self.widget, "status", headers={"runs": self.table.horizontalHeader()}
        )

        # Poll once per second while visible: keeps the chart regular, shows
        # a stuck transfer as speed 0, and notices a crashed or hung daemon
        # even when no signal arrives.
        self._timer = QTimer(self.widget)
        self._timer.setInterval(POLL_INTERVAL_MS)
        self._timer.timeout.connect(self._on_tick)
        self._timer.start()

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
        if self._reloading:
            return
        self._reloading = True
        try:
            await self._reload_status()
            await self._reload_runs()
        finally:
            self._reloading = False

    # ---- liveness polling ------------------------------------------------

    def _on_tick(self) -> None:
        if self.widget.isVisible() and not self._polling and not self._reloading:
            asyncio.get_event_loop().create_task(self._poll())

    async def _poll(self) -> None:
        self._polling = True
        try:
            now = time.monotonic()
            if not self.client.connected:
                # Unreachable: retry now and then, without re-running the
                # (privileged) diagnostics on every tick.
                if now - self._last_reconnect < RECONNECT_SECONDS:
                    return
                self._last_reconnect = now
                try:
                    await self.client.connect()
                except Exception as exc:  # noqa: BLE001
                    log.debug("backup service still unreachable: %s", exc)
                    return
            try:
                status = await self.client.get_status(timeout=POLL_TIMEOUT_SECONDS)
            except Exception as exc:  # noqa: BLE001
                if self._reachable is not False:
                    log.warning("lost the backup service: %s", exc)
                    self._last_reconnect = now
                    await self.reload()
                return
            key = tuple(status.get(name, "") for name in RELOAD_KEYS)
            if self._reachable is not True or key != self._last_key:
                await self.reload()
                return
            # Nothing changed, but "Last backup: 5 minutes ago" ages.
            self._render_summary(status)
            if status.get("state") == "running":
                self._render_progress(status)
        finally:
            self._polling = False

    async def _reload_status(self) -> None:
        connection_error: str | None = None
        if not self.client.connected:
            try:
                await self.client.connect()
            except Exception as exc:  # noqa: BLE001
                log.debug("reconnection attempt failed: %s", exc)

        try:
            status = await self.client.get_status(timeout=POLL_TIMEOUT_SECONDS)
        except Exception as exc:  # noqa: BLE001
            log.error("could not load status in status window: %s", exc)
            err = localized(exc) or _("the backup service is not responding")
            status = {"state": "error", "last_error": err}
            # A failed or timed-out call disconnects the client.
            connection_error = await self._daemon_unreachable_full_message(err)

        self._reachable = connection_error is None
        self._last_key = (
            tuple(status.get(name, "") for name in RELOAD_KEYS)
            if connection_error is None
            else None
        )

        view = self._render_summary(status)

        has_error = False
        if connection_error:
            has_error = True
            self._set_warning_html(
                "<b>" + _html_escape(_("Backup service unreachable")) + "</b><br><br>"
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
                self._set_warning_html(
                    f"<b>{_html_escape(_('Backup error'))}</b><br>{_html_escape(first)}"
                )
                self._maybe_auto_setup_wizard(last_error)
            elif dest_check == "failed" and dest_err:
                has_error = True
                self._set_warning_html(
                    "<b>" + _html_escape(_("Destination check failed")) + "</b><br>"
                    + _html_escape(dest_err.splitlines()[0])
                )
                self._maybe_auto_setup_wizard(dest_err)
            elif schedule_warning(status):
                has_error = True
                self._set_warning_html(
                    "<b>" + _html_escape(_("No automatic backups")) + "</b><br>"
                    + _html_escape(schedule_warning(status))
                )
            else:
                self.lbl_daemon_warning.setVisible(False)

        buttons = status_buttons(view, reachable=connection_error is None)
        self.btn_backup.setVisible(buttons.backup)
        self.btn_cancel.setVisible(buttons.cancel)
        self.btn_pause_transfer.setVisible(buttons.pause_transfer)
        self.btn_resume_transfer.setVisible(buttons.resume_transfer)
        self.btn_pause.setVisible(buttons.pause_schedule)
        self.btn_resume.setVisible(buttons.resume_schedule)
        self.btn_refresh.setVisible(has_error)
        self.btn_start_service.setVisible(connection_error is not None)

        if status.get("state") == "running" and connection_error is None:
            self._render_progress(status)
        else:
            self._monitor.reset()
            self.progress_box.setVisible(False)

    def _render_summary(self, status: dict[str, str]):
        """Title, detail and destination lines; relative times use the clock now."""
        view = build_view(status)
        self.lbl_title.setText(view.title)
        self.lbl_detail.setText(view.tooltip)
        # While a backup runs, the progress box repeats this line below.
        self.lbl_detail.setVisible(status.get("state") != "running")
        self.lbl_destination.setText(view.destination_info)
        self.lbl_destination.setVisible(bool(view.destination_info))
        space = space_info(status)
        self.lbl_space.setText(space)
        self.lbl_space.setVisible(bool(space))
        return view

    def _status_qicon(self, status: str):
        """Theme icon for a stored run status, with Qt's own icon as fallback."""
        from PyQt6.QtGui import QIcon
        from PyQt6.QtWidgets import QStyle

        fallback = {
            "success": QStyle.StandardPixmap.SP_DialogApplyButton,
            "warning": QStyle.StandardPixmap.SP_MessageBoxWarning,
            "error": QStyle.StandardPixmap.SP_MessageBoxCritical,
            "running": QStyle.StandardPixmap.SP_BrowserReload,
            "info": QStyle.StandardPixmap.SP_MessageBoxInformation,
        }[status_severity(status)]
        return QIcon.fromTheme(
            status_icon(status), self.widget.style().standardIcon(fallback)
        )

    def _render_progress(self, status: dict[str, str]) -> None:
        """Show the running transfer; called once per poll (about 1 Hz)."""
        now = time.monotonic()
        figures = self._monitor.update(now, status)

        self.progress_box.setVisible(True)
        if figures.percent is not None:
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(figures.percent)
        else:
            self.progress_bar.setRange(0, 0 if not figures.paused else 1)
        self.lbl_progress.setText(progress_title(figures))

        warning = stall_warning(figures)
        self.lbl_stall.setText(warning or "")
        self.lbl_stall.setVisible(warning is not None)

        # The rates of the last second, as the CLI prints them.
        self.lbl_sent.setText(_format_bytes(figures.bytes_sent))
        self.lbl_speed.setText(_format_speed(figures.speed))
        self.lbl_disk.setText(_format_speed(figures.disk_speed or 0.0))
        self.lbl_disk_caption.setVisible(figures.has_disk)
        self.lbl_disk.setVisible(figures.has_disk)
        self.lbl_elapsed.setText(_format_duration(figures.elapsed))
        share = progress_text(figures)
        self.lbl_share.setText(share or "—")
        self.lbl_share_caption.setVisible(share is not None)
        self.lbl_share.setVisible(share is not None)
        remaining = remaining_text(figures)
        self.lbl_remaining.setText(remaining or "—")
        self.lbl_remaining_caption.setVisible(remaining is not None)
        self.lbl_remaining.setVisible(remaining is not None)
        self.lbl_chart.setText(chart_title(figures.has_disk, CHART_SECONDS))
        self.speed_chart.set_points(self._monitor.chart_points(now, figures))
    RECOVERY_COMMANDS = (
        "  sudo systemctl restart btrfs-remote-backup-daemon\n"
        "  sudo systemctl enable btrfs-remote-backup-daemon\n"
        "  systemctl status btrfs-remote-backup-daemon\n"
    )

    def _daemon_unreachable_message(self, err: str, check_output: str) -> str:
        """Build the full message shown when the daemon D-Bus API is
        unreachable.  ``check_output`` is the live output of
        `btrfs-remote-backup check` -- a current report of the configuration,
        the destination reachability and daemon health -- rather than a stale
        block of journal lines."""
        dbus_error = ""
        if err and "not connected" not in err.lower():
            dbus_error = "\n\n" + _("D-Bus error: {error}").format(error=err)
        return (
            _(
                "The btrfs-remote-backup daemon is not running or not reachable.\n"
                "Backups (scheduled or manual) will not run until it is started."
            )
            + "\n\n"
            + _("Try these commands in a terminal:")
            + "\n"
            + self.RECOVERY_COMMANDS
            + "\n\nbtrfs-remote-backup check:\n"
            + check_output
            + dbus_error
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
        from .remote_setup import shows_remote_setup_needed

        if self._setup_wizard_auto_launched:
            return
        if not (
            shows_remote_setup_needed(self._last_check_output)
            or shows_remote_setup_needed(hint)
        ):
            return
        self._setup_wizard_auto_launched = True
        asyncio.get_event_loop().create_task(self._run_remote_setup())

    async def _run_remote_setup(self) -> None:
        from .remote_setup import (
            RemoteSetupWizard,
            load_config_for_setup,
            run_guarded_remote_setup,
            save_setup_result,
        )

        # Read the current (root-owned) configuration first, so the setup only
        # replaces the destination and retention instead of the whole file.
        base, problem = await load_config_for_setup(self.client)

        def run_wizard() -> bool:
            from PyQt6.QtWidgets import QMessageBox

            wizard = RemoteSetupWizard(parent=self.widget)
            if not (wizard.exec() and wizard.result):
                return False
            if problem:
                answer = QMessageBox.question(
                    self.widget,
                    _("Replace the configuration?"),
                    _(
                        "The current configuration could not be read:\n"
                        "{problem}\n\nWrite a new configuration from the remote setup "
                        "values and the detected subvolumes? Settings that are not part "
                        "of the remote setup (sources, schedule, paths) are reset."
                    ).format(problem=problem),
                )
                if answer != QMessageBox.StandardButton.Yes:
                    return False
            try:
                save_setup_result(wizard.result, wizard.retention, base=base)
            except Exception as exc:  # noqa: BLE001
                log.error("could not save the remote setup result: %s", exc)
                return False
            return True

        await run_guarded_remote_setup(self.client, self.widget, run_wizard)
        await self.reload()

    async def _reload_runs(self) -> None:
        from PyQt6.QtWidgets import QTableWidgetItem

        try:
            runs = await self.client.list_runs(15)
        except Exception as exc:  # noqa: BLE001
            log.error("could not load runs in status window: %s", exc)
            return

        self.table.setRowCount(len(runs))
        for row, run in enumerate(runs):
            when, source, status_str, size, took, detail = format_run(run)
            status_item = QTableWidgetItem(status_str)
            # The column text is translated; the icon follows the stored status.
            status_item.setIcon(self._status_qicon(run.get("status", "")))
            figures = []
            for text in (size, took):
                item = QTableWidgetItem(text)
                item.setTextAlignment(
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
                )
                figures.append(item)
            for col, item in enumerate(
                [
                    QTableWidgetItem(when),
                    QTableWidgetItem(source),
                    status_item,
                    *figures,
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
        asyncio.get_event_loop().create_task(
            self._control(self.client.cancel_backup, N_("Could not cancel the backup"))
        )

    def _on_pause_transfer(self) -> None:
        asyncio.get_event_loop().create_task(
            self._control(self.client.pause_transfer, N_("Could not pause the backup"))
        )

    def _on_resume_transfer(self) -> None:
        asyncio.get_event_loop().create_task(
            self._control(self.client.resume_transfer, N_("Could not resume the backup"))
        )

    def _on_pause(self) -> None:
        asyncio.get_event_loop().create_task(
            self._control(
                lambda: self.client.pause(60), N_("Could not pause automatic backups")
            )
        )

    def _on_resume(self) -> None:
        asyncio.get_event_loop().create_task(
            self._control(self.client.resume, N_("Could not resume automatic backups"))
        )

    async def _control(self, call, failure_msgid: str) -> None:
        """Send one control request to the daemon and show the outcome.

        Talks to the daemon directly instead of through the tray, so the
        buttons work whatever opened this window, and a refusal (polkit
        denied, the run already finished) is reported instead of ignored.
        """
        from PyQt6.QtWidgets import QMessageBox

        from .remote_setup import run_modal

        # ``failure_msgid`` is English for the journal and translated for the dialog.
        failure_title = _(failure_msgid)
        # Dialogs go through run_modal: a nested Qt loop inside this task
        # would re-enter the 1 Hz polling tasks.
        try:
            if not self.client.connected:
                await self.client.connect()
            accepted = await call()
        except Exception as exc:  # noqa: BLE001
            log.error("%s: %s", failure_msgid, exc)
            message = localized(exc)
            await run_modal(lambda: QMessageBox.warning(self.widget, failure_title, message))
            accepted = True  # already reported
        if not accepted:
            await run_modal(
                lambda: QMessageBox.information(
                    self.widget,
                    failure_title,
                    _("The backup service declined the request; "
                    "the backup may already have finished."),
                )
            )
        await self.reload()
        if self.applet is not None:
            self.applet.schedule_refresh()

    def _on_refresh(self) -> None:
        asyncio.get_event_loop().create_task(self.reload())

    def _on_start_service(self) -> None:
        asyncio.get_event_loop().create_task(self._start_service())

    async def _start_service(self) -> None:
        from .auth_helper import restart_daemon_and_connect

        await restart_daemon_and_connect(self.client)
        await self.reload()

    def _on_nav_restore(self) -> None:
        if self.applet:
            self.applet.action_restore()

    def _on_nav_history(self) -> None:
        if self.applet:
            self.applet.action_history()

    def _on_nav_settings(self) -> None:
        if self.applet:
            self.applet.action_settings()
