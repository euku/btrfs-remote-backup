"""Snapshot history window and run-history helpers.

The window shows the snapshots that exist -- locally and on the destination,
for every source -- like ``btrfs-remote-backup list``.  The history of backup
*runs* (including failed ones) is the status window's "Recent Backup Runs".
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime

from ..core.transfer import format_run_figures
from ..i18n import N_, _
from .client import DBusBackupClient

log = logging.getLogger(__name__)

#: How each stored run status is graded in the run list.  Anything that did
#: not finish a backup but needs no repair is a warning; unknown statuses
#: (a newer daemon) are only informational.
STATUS_SEVERITY = {
    "success": "success",
    "failed": "error",
    "needs-full-send": "warning",
    "cancelled": "warning",
    "interrupted": "warning",
    "running": "running",
}

SEVERITY_ICONS = {
    "success": "dialog-ok",
    "warning": "dialog-warning",
    "error": "dialog-error",
    "running": "view-refresh",
    "info": "dialog-information",
}


#: Run statuses and strategies as stored in the history, marked for translation.
RUN_WORDS = (
    N_("success"),
    N_("failed"),
    N_("needs-full-send"),
    N_("running"),
    N_("cancelled"),
    N_("interrupted"),
    N_("full"),
    N_("incremental"),
)


def _word(value: str) -> str:
    """Translate a known status/strategy word; anything else is shown as is."""
    return _(value) if value in RUN_WORDS else value


def status_severity(status: str) -> str:
    """``success``, ``warning``, ``error``, ``running`` or ``info`` for a run status.

    Takes the status as stored (``run["status"]``), not the translated
    column text of :func:`format_run`.
    """
    return STATUS_SEVERITY.get(status, "info")


def status_icon(status: str) -> str:
    """Theme icon name for a stored run status, by its severity."""
    return SEVERITY_ICONS[status_severity(status)]


def _run_duration(run: dict[str, str]) -> float | None:
    if run.get("status") == "interrupted":
        return None  # "finished" is when the service came back
    try:
        started = datetime.fromisoformat(run["started"])
        finished = datetime.fromisoformat(run["finished"])
    except (KeyError, ValueError):
        return None  # still running, or a field is missing
    return max((finished - started).total_seconds(), 0.0)


def format_run(run: dict[str, str]) -> tuple[str, str, str, str, str, str]:
    """``(when, source, status, size, duration, detail)`` columns for one run."""
    started = run.get("started", "").replace("T", " ")[:19]
    detail = run.get("message") or run.get("snapshot") or ""
    strategy = _word(run.get("strategy") or "")
    if strategy and not run.get("message"):
        detail = f"{strategy}: {detail}" if detail else strategy
    first_line = detail.splitlines()[0] if detail else ""
    raw_bytes = run.get("bytes_sent", "")
    size, took = format_run_figures(
        int(raw_bytes) if raw_bytes.isdigit() else None, _run_duration(run)
    )
    return (
        started,
        run.get("source", ""),
        _word(run.get("status", "")),
        size,
        took,
        first_line,
    )


@dataclass(frozen=True)
class InventoryRow:
    """One snapshot, and on which side(s) of the link it exists."""

    source: str
    name: str
    created: str
    local: bool
    destination: bool


@dataclass(frozen=True)
class Inventory:
    rows: list[InventoryRow]
    #: ``(source, location, message)`` for sides that could not be listed.
    errors: list[tuple[str, str, str]]
    #: ``source -> (local count, destination count)``
    counts: dict[str, tuple[int, int]]


def build_inventory(entries: list[dict[str, str]]) -> Inventory:
    """Merge ``ListAllSnapshots`` rows into one row per snapshot name.

    Newest first within each source; sources keep the configured order.
    """
    merged: dict[tuple[str, str], dict[str, object]] = {}
    errors: list[tuple[str, str, str]] = []
    counts: dict[str, list[int]] = {}
    for entry in entries:
        source = entry.get("source", "")
        location = entry.get("location", "")
        side = 0 if location == "local" else 1
        counts.setdefault(source, [0, 0])
        if entry.get("error"):
            errors.append((source, location, entry["error"]))
            continue
        name = entry.get("name", "")
        if not name:
            continue
        counts[source][side] += 1
        row = merged.setdefault(
            (source, name),
            {"created": entry.get("created", ""), "local": False, "destination": False},
        )
        row["local" if side == 0 else "destination"] = True
    order = {source: index for index, source in enumerate(counts)}
    rows = [
        InventoryRow(
            source=source,
            name=name,
            created=str(data["created"]).replace("T", " ")[:19],
            local=bool(data["local"]),
            destination=bool(data["destination"]),
        )
        for (source, name), data in merged.items()
    ]
    rows.sort(key=lambda r: r.created, reverse=True)
    rows.sort(key=lambda r: order.get(r.source, 0))
    return Inventory(
        rows=rows,
        errors=errors,
        counts={source: (pair[0], pair[1]) for source, pair in counts.items()},
    )


def describe_counts(inventory: Inventory) -> str:
    """'home: 2 local, 31 on the destination · root: …'."""
    return " · ".join(
        _("{source}: {local} local, {destination} on the destination").format(
            source=source, local=local, destination=dest
        )
        for source, (local, dest) in inventory.counts.items()
    )


class HistoryWindow:  # pragma: no cover - requires a display
    """Snapshots of every source, local and on the destination."""

    COLUMNS = [N_("Source"), N_("Snapshot"), N_("Local"), N_("Destination")]

    def __init__(self, client: DBusBackupClient) -> None:
        from PyQt6.QtWidgets import (
            QHBoxLayout,
            QLabel,
            QPushButton,
            QTableWidget,
            QVBoxLayout,
            QWidget,
        )

        from .window_state import remember_window

        self.client = client
        self.widget = QWidget()
        self.widget.setWindowTitle(_("Snapshot History"))
        self.widget.resize(760, 420)

        self.lbl_summary = QLabel(_("Loading snapshots…"))
        self.lbl_summary.setWordWrap(True)
        self.lbl_errors = QLabel()
        self.lbl_errors.setWordWrap(True)
        self.lbl_errors.setVisible(False)
        self.btn_refresh = QPushButton(_("Refresh"))
        self.btn_refresh.clicked.connect(
            lambda: asyncio.get_event_loop().create_task(self.reload())
        )

        self.table = QTableWidget(0, len(self.COLUMNS))
        self.table.setHorizontalHeaderLabels([_(column) for column in self.COLUMNS])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.verticalHeader().setVisible(False)

        top = QHBoxLayout()
        top.addWidget(self.lbl_summary, 1)
        top.addWidget(self.btn_refresh)
        layout = QVBoxLayout(self.widget)
        layout.addLayout(top)
        layout.addWidget(self.lbl_errors)
        layout.addWidget(self.table)

        self._state = remember_window(
            self.widget, "history", headers={"table": self.table.horizontalHeader()}
        )
        self._loading = False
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

        if self._loading:
            return
        self._loading = True
        self.btn_refresh.setEnabled(False)
        try:
            try:
                if not self.client.connected:
                    await self.client.connect()
                # Listing over SSH takes a while; a hung service must not
                # leave the window "loading" forever.
                entries = await asyncio.wait_for(self.client.list_all_snapshots(), 120)
            except Exception as exc:  # noqa: BLE001
                log.error("could not load the snapshot list: %s", exc)
                self.lbl_summary.setText(
                    _("Could not load the snapshot list: {error}").format(error=exc)
                )
                return
            inventory = build_inventory(entries)
            self.lbl_summary.setText(describe_counts(inventory) or _("No sources configured."))
            if inventory.errors:
                self.lbl_errors.setText(
                    "\n".join(
                        f"⚠ {source} ({location}): {message}"
                        for source, location, message in inventory.errors
                    )
                )
            self.lbl_errors.setVisible(bool(inventory.errors))

            self.table.setRowCount(len(inventory.rows))
            yes = QIcon.fromTheme("dialog-ok")
            for row, item in enumerate(inventory.rows):
                cells = [QTableWidgetItem(item.source), QTableWidgetItem(item.created)]
                for present in (item.local, item.destination):
                    cell = QTableWidgetItem(_("yes") if present else "—")
                    if present:
                        cell.setIcon(yes)
                    cells.append(cell)
                cells[1].setToolTip(item.name)
                for column, cell in enumerate(cells):
                    self.table.setItem(row, column, cell)
            if not self._state.restored_headers:
                self.table.resizeColumnsToContents()
        finally:
            self._loading = False
            self.btn_refresh.setEnabled(True)
