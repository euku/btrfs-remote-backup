"""Snapshot history window."""

from __future__ import annotations

import asyncio
import logging

from .client import DBusBackupClient

log = logging.getLogger(__name__)

STATUS_ICONS = {
    "success": "dialog-ok",
    "failed": "dialog-error",
    "needs-full-send": "dialog-warning",
    "running": "view-refresh",
}


def status_icon(status: str) -> str:
    """Theme icon name for a run status."""
    return STATUS_ICONS.get(status, "dialog-information")


def format_run(run: dict[str, str]) -> tuple[str, str, str, str]:
    """``(when, source, status, detail)`` columns for one run."""
    started = run.get("started", "").replace("T", " ")[:19]
    detail = run.get("message") or run.get("snapshot") or ""
    strategy = run.get("strategy") or ""
    if strategy and not run.get("message"):
        detail = f"{strategy}: {detail}" if detail else strategy
    first_line = detail.splitlines()[0] if detail else ""
    return started, run.get("source", ""), run.get("status", ""), first_line


class HistoryWindow:  # pragma: no cover - requires a display
    """Plain table of recent runs."""

    def __init__(self, client: DBusBackupClient) -> None:
        from PyQt6.QtWidgets import QTableWidget, QVBoxLayout, QWidget

        self.client = client
        self.widget = QWidget()
        self.widget.setWindowTitle("Snapshot History")
        self.widget.resize(760, 420)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["When", "Source", "Status", "Detail"])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)

        layout = QVBoxLayout(self.widget)
        layout.addWidget(self.table)
        asyncio.get_event_loop().create_task(self.reload())

    def show(self) -> None:
        self.widget.show()
        asyncio.get_event_loop().create_task(self.reload())

    def raise_(self) -> None:
        self.widget.raise_()
        self.widget.activateWindow()

    async def reload(self) -> None:
        from PyQt6.QtGui import QIcon
        from PyQt6.QtWidgets import QTableWidgetItem

        try:
            runs = await self.client.list_runs(50)
        except Exception as exc:  # noqa: BLE001
            log.error("could not load history: %s", exc)
            return
        self.table.setRowCount(len(runs))
        for row, run in enumerate(runs):
            when, source, status, detail = format_run(run)
            status_item = QTableWidgetItem(status)
            status_item.setIcon(QIcon.fromTheme(status_icon(status)))
            for column, item in enumerate(
                [
                    QTableWidgetItem(when),
                    QTableWidgetItem(source),
                    status_item,
                    QTableWidgetItem(detail),
                ]
            ):
                self.table.setItem(row, column, item)
        self.table.resizeColumnsToContents()
