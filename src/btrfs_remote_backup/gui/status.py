"""Status and overview window."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from .client import DBusBackupClient
from .history import format_run, status_icon
from .presenter import build_view

log = logging.getLogger(__name__)


class StatusWindow:  # pragma: no cover - requires a display
    """Overview window showing current status, recent backups, and navigation."""

    def __init__(self, client: DBusBackupClient, applet: Any | None = None) -> None:
        from PyQt6.QtWidgets import (
            QGroupBox,
            QHBoxLayout,
            QHeaderView,
            QLabel,
            QPushButton,
            QTableWidget,
            QVBoxLayout,
            QWidget,
        )

        self.client = client
        self.applet = applet

        self.widget = QWidget()
        self.widget.setWindowTitle("Btrfs Remote Backup — Status & Overview")
        self.widget.resize(680, 500)

        # Status Summary Box
        self.status_box = QGroupBox("Current Status")
        status_layout = QVBoxLayout(self.status_box)

        self.lbl_title = QLabel("Initializing...")
        self.lbl_title.setStyleSheet("font-size: 14pt; font-weight: bold;")
        self.lbl_detail = QLabel()
        self.lbl_detail.setWordWrap(True)
        # Destination health (from the daemon's own check, run as root with
        # the real backup credentials -- visible even before any backup ran).
        self.lbl_destination = QLabel()
        self.lbl_destination.setWordWrap(True)

        status_layout.addWidget(self.lbl_title)
        status_layout.addWidget(self.lbl_detail)
        status_layout.addWidget(self.lbl_destination)

        # Quick Actions Layout
        btn_layout = QHBoxLayout()
        self.btn_backup = QPushButton("Back Up Now")
        self.btn_cancel = QPushButton("Cancel Backup")
        self.btn_pause = QPushButton("Pause")
        self.btn_resume = QPushButton("Resume")

        btn_layout.addWidget(self.btn_backup)
        btn_layout.addWidget(self.btn_cancel)
        btn_layout.addWidget(self.btn_pause)
        btn_layout.addWidget(self.btn_resume)
        btn_layout.addStretch()

        status_layout.addLayout(btn_layout)

        # Recent Backups Box
        history_box = QGroupBox("Recent Backups")
        history_layout = QVBoxLayout(history_box)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["When", "Source", "Status", "Detail"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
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

        self.btn_nav_restore.clicked.connect(self._on_nav_restore)
        self.btn_nav_history.clicked.connect(self._on_nav_history)
        self.btn_nav_settings.clicked.connect(self._on_nav_settings)

        asyncio.get_event_loop().create_task(self.reload())

    def show(self) -> None:
        self.widget.show()
        asyncio.get_event_loop().create_task(self.reload())

    def raise_(self) -> None:
        self.widget.raise_()
        self.widget.activateWindow()

    async def reload(self) -> None:
        await self._reload_status()
        await self._reload_runs()

    async def _reload_status(self) -> None:
        try:
            status = await self.client.get_status()
        except Exception as exc:  # noqa: BLE001
            log.error("could not load status in status window: %s", exc)
            status = {"state": "error", "last_error": str(exc)}

        view = build_view(status)
        self.lbl_title.setText(view.title)
        self.lbl_detail.setText(view.tooltip)
        self.lbl_destination.setText(view.destination_info)
        self.lbl_destination.setVisible(bool(view.destination_info))

        self.btn_backup.setVisible(view.can_backup)
        self.btn_cancel.setVisible(view.can_cancel)
        self.btn_pause.setVisible(not view.is_paused and not view.can_cancel)
        self.btn_resume.setVisible(view.is_paused and not view.can_cancel)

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
            self.applet.action_backup()
            asyncio.get_event_loop().create_task(self.reload())

    def _on_cancel(self) -> None:
        if self.applet:
            self.applet.action_cancel()
            asyncio.get_event_loop().create_task(self.reload())

    def _on_pause(self) -> None:
        if self.applet:
            self.applet.action_pause()
            asyncio.get_event_loop().create_task(self.reload())

    def _on_resume(self) -> None:
        if self.applet:
            self.applet.action_resume()
            asyncio.get_event_loop().create_task(self.reload())

    def _on_nav_restore(self) -> None:
        if self.applet:
            self.applet.action_restore()

    def _on_nav_history(self) -> None:
        if self.applet:
            self.applet.action_history()

    def _on_nav_settings(self) -> None:
        if self.applet:
            self.applet.action_settings()
