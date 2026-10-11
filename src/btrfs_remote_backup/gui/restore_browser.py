"""Restore browser window (milestone M3, GUI half).

Layout mirrors the design: a snapshot timeline on the right, a file tree on the
left.  Picking a different point in time re-roots the tree at the same path, so
you can step back through versions of the folder you are looking at.

Standard QtWidgets only, no stylesheets: it inherits Breeze like any KDE app.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from ..i18n import _, localized
from .client import DBusBackupClient
from .presenter import humanize_bytes

log = logging.getLogger(__name__)


def format_snapshot_label(created: str, now: datetime | None = None) -> str:
    """'Today, 14:05' / 'Yesterday, 09:12' / '3 Sep 2026, 22:41'."""
    now = now or datetime.now()
    try:
        moment = datetime.fromisoformat(created)
    except ValueError:
        return created
    if moment.date() == now.date():
        return _("Today, {time}").format(time=f"{moment:%H:%M}")
    if (now.date() - moment.date()).days == 1:
        return _("Yesterday, {time}").format(time=f"{moment:%H:%M}")
    # Translated as a whole: strftime month names follow the C locale.
    return moment.strftime(_("%-d %b %Y, %H:%M"))


def sort_entries(entries: list[dict[str, str]]) -> list[dict[str, str]]:
    """Directories first, then case-insensitive by name -- Dolphin's order."""
    return sorted(
        entries, key=lambda e: (e.get("type") != "dir", e.get("name", "").lower())
    )


def format_entry_size(entry: dict[str, str]) -> str:
    if entry.get("type") == "dir":
        return ""
    try:
        return humanize_bytes(int(entry.get("size", "0")))
    except ValueError:
        return ""


def parent_path(path: str) -> str:
    """Parent of a snapshot-relative path ('' at the root)."""
    path = path.strip("/")
    if "/" not in path:
        return ""
    return path.rsplit("/", 1)[0]


class RestoreBrowser:  # pragma: no cover - requires a display
    """Two-pane restore window."""

    def __init__(self, client: DBusBackupClient) -> None:
        from PyQt6.QtWidgets import (
            QComboBox,
            QHBoxLayout,
            QLabel,
            QListWidget,
            QPushButton,
            QTreeWidget,
            QVBoxLayout,
            QWidget,
        )

        self.client = client
        self.widget = QWidget()
        self.widget.setWindowTitle(_("Restore Files"))
        self.widget.resize(900, 600)

        self.source_box = QComboBox()
        self.snapshot_list = QListWidget()
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels([_("Name"), _("Size"), _("Modified")])
        self.tree.setSelectionMode(QTreeWidget.SelectionMode.ExtendedSelection)
        self.path_label = QLabel("/")
        self.up_button = QPushButton(_("Up"))
        self.restore_button = QPushButton(_("Restore…"))
        self.restore_button.setEnabled(False)

        left = QVBoxLayout()
        header = QHBoxLayout()
        header.addWidget(QLabel(_("Source:")))
        header.addWidget(self.source_box, 1)
        left.addLayout(header)
        nav = QHBoxLayout()
        nav.addWidget(self.up_button)
        nav.addWidget(self.path_label, 1)
        left.addLayout(nav)
        left.addWidget(self.tree, 1)
        left.addWidget(self.restore_button)

        right = QVBoxLayout()
        right.addWidget(QLabel(_("Snapshots")))
        right.addWidget(self.snapshot_list, 1)

        layout = QHBoxLayout(self.widget)
        layout.addLayout(left, 3)
        layout.addLayout(right, 1)

        self.current_source = ""
        self.current_snapshot = ""
        self.current_path = ""

        self.source_box.currentTextChanged.connect(self._on_source_changed)
        self.snapshot_list.currentRowChanged.connect(self._on_snapshot_changed)
        self.tree.itemDoubleClicked.connect(self._on_open)
        self.tree.itemSelectionChanged.connect(self._on_selection)
        self.up_button.clicked.connect(self._on_up)
        self.restore_button.clicked.connect(self._on_restore)

        self._snapshots: list[dict[str, str]] = []

        from .window_state import remember_window

        remember_window(self.widget, "restore", headers={"files": self.tree.header()})
        asyncio.get_event_loop().create_task(self._load_sources())

    def show(self) -> None:
        self.widget.show()

    def raise_(self) -> None:
        self.widget.raise_()
        self.widget.activateWindow()

    async def _load_sources(self) -> None:
        try:
            sources = await self.client.sources()
        except Exception as exc:  # noqa: BLE001
            log.error("could not list sources: %s", exc)
            return
        self.source_box.addItems(sources)

    def _on_source_changed(self, source: str) -> None:
        self.current_source = source
        asyncio.get_event_loop().create_task(self._load_snapshots())

    async def _load_snapshots(self) -> None:
        self.snapshot_list.clear()
        self._snapshots = await self.client.list_snapshots(self.current_source)
        for snapshot in self._snapshots:
            self.snapshot_list.addItem(format_snapshot_label(snapshot["created"]))
        if self._snapshots:
            self.snapshot_list.setCurrentRow(0)

    def _on_snapshot_changed(self, row: int) -> None:
        if 0 <= row < len(self._snapshots):
            self.current_snapshot = self._snapshots[row]["name"]
            asyncio.get_event_loop().create_task(self._load_tree())

    async def _load_tree(self) -> None:
        from PyQt6.QtWidgets import QTreeWidgetItem

        self.tree.clear()
        self.path_label.setText("/" + self.current_path)
        try:
            entries = await self.client.browse(
                self.current_source, self.current_snapshot, self.current_path
            )
        except Exception as exc:  # noqa: BLE001
            log.error("browse failed: %s", exc)
            return
        for entry in sort_entries(entries):
            item = QTreeWidgetItem(
                [entry["name"], format_entry_size(entry), entry.get("modified", "")]
            )
            item.setData(0, 0x0100, entry)
            self.tree.addTopLevelItem(item)

    def _on_open(self, item: object) -> None:
        entry = item.data(0, 0x0100)
        if entry and entry.get("type") == "dir":
            self.current_path = entry["path"]
            asyncio.get_event_loop().create_task(self._load_tree())

    def _on_up(self) -> None:
        self.current_path = parent_path(self.current_path)
        asyncio.get_event_loop().create_task(self._load_tree())

    def _on_selection(self) -> None:
        self.restore_button.setEnabled(bool(self.tree.selectedItems()))

    def _on_restore(self) -> None:
        from PyQt6.QtWidgets import QFileDialog

        paths = [
            item.data(0, 0x0100)["path"] for item in self.tree.selectedItems()
        ]
        target = QFileDialog.getExistingDirectory(self.widget, _("Restore to…"))
        if not target:
            return
        asyncio.get_event_loop().create_task(self._restore(paths, target))

    async def _restore(self, paths: list[str], target: str) -> None:
        from PyQt6.QtWidgets import QMessageBox

        try:
            where = await self.client.restore_paths(
                self.current_source, self.current_snapshot, paths, target, False
            )
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self.widget, _("Restore failed"), localized(exc))
            return
        QMessageBox.information(
            self.widget,
            _("Restore complete"),
            _("{count} item(s) restored to {path}").format(count=len(paths), path=where),
        )
