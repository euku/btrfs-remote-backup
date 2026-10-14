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
from pathlib import Path, PurePosixPath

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


def format_entry_modified(entry: dict[str, str], now: datetime | None = None) -> str:
    """The entry's mtime, written like the snapshot list beside it."""
    modified = entry.get("modified", "")
    return format_snapshot_label(modified, now) if modified else ""


# Freedesktop icon names, so the entries look as they do in Dolphin.
_ENTRY_ICONS = {"dir": "folder", "link": "inode-symlink"}


def entry_icon_name(entry: dict[str, str]) -> str:
    """Theme icon for an entry ("" for a plain file: no icon)."""
    return _ENTRY_ICONS.get(entry.get("type", ""), "")


def parent_path(path: str) -> str:
    """Parent of a snapshot-relative path ('' at the root)."""
    path = path.strip("/")
    if "/" not in path:
        return ""
    return path.rsplit("/", 1)[0]


# How the daemon reports a folder that is not in the snapshot: locally
# (restore/service.py) and from the receiver (LIST).  Daemon errors stay
# English, so matching them is stable.
_MISSING_FOLDER_ERRORS = ("not a directory inside the snapshot", "path not found in snapshot")


def is_missing_folder(error: object) -> bool:
    """Whether a browse error means only that the folder does not exist there.

    Anything else -- a refused or cancelled authorization, a lost connection
    -- would fail again for every folder above it.
    """
    message = str(error)
    return any(marker in message for marker in _MISSING_FOLDER_ERRORS)


def locate_in_sources(
    path: str, sources: list[tuple[str, str]]
) -> tuple[str, str] | None:
    """``(source, snapshot-relative path)`` of a live ``path``, or None.

    ``sources`` are ``(name, subvolume)`` pairs; both sides should already be
    resolved.  Paths are compared by component, so ``/home/al`` does not
    claim ``/home/alice``, and the deepest subvolume wins: a nested
    subvolume is not part of its parent's snapshots, so when it is a source
    of its own, that is where its history is.
    """
    target = PurePosixPath(path)
    best: tuple[int, str, str] | None = None
    for name, subvolume in sources:
        root = PurePosixPath(subvolume)
        if not target.is_relative_to(root):
            continue
        depth = len(root.parts)
        if best is None or depth > best[0]:
            relative = target.relative_to(root).as_posix()
            best = (depth, name, "" if relative == "." else relative)
    return None if best is None else (best[1], best[2])


def restore_location(
    path: Path, sources: list[tuple[str, Path]]
) -> tuple[str, str, str] | None:
    """Where to open the browser for a live ``path`` (the Dolphin menu).

    Returns ``(source, folder, entry)``: a folder opens on its own content
    (``entry`` is ""), a file opens its folder with the file selected.  The
    parent is resolved but not the last component, so a symlink is found as
    the link that was backed up rather than as its target.  None when the
    path is outside every source.
    """
    path = Path(path).absolute()
    if path.name:
        path = path.parent.resolve() / path.name
    is_folder = path.is_dir() and not path.is_symlink()
    located = locate_in_sources(
        str(path), [(name, str(Path(subvolume).resolve())) for name, subvolume in sources]
    )
    if located is None:
        return None
    source, relative = located
    if is_folder or not relative:
        return source, relative, ""
    return source, parent_path(relative), PurePosixPath(relative).name


class RestoreBrowser:  # pragma: no cover - requires a display
    """Two-pane restore window."""

    def __init__(
        self,
        client: DBusBackupClient,
        source: str = "",
        path: str = "",
        select: str = "",
    ) -> None:
        """``source``/``path`` open the browser at a folder (e.g. from
        Dolphin); ``select`` names an entry there to select."""
        from PyQt6.QtCore import Qt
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
        self.tree.setRootIsDecorated(False)  # a flat listing: no expander gap
        self.tree.headerItem().setTextAlignment(
            1, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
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
        # The folder shown, and the folder the user navigated to: when the
        # latter is missing from a snapshot the browser shows the nearest
        # folder above it, but tries it again in the next snapshot picked.
        self.current_path = self.wanted_path = path.strip("/")
        self._initial_source = source
        self._select = select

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
        # Filled silently and then selected once: every index change would
        # start its own snapshot load for a different source.
        self.source_box.blockSignals(True)
        self.source_box.addItems(sources)
        if self._initial_source in sources:
            self.source_box.setCurrentText(self._initial_source)
        else:  # the path belongs to a source the daemon does not list
            self.current_path = self.wanted_path = ""
            self._select = ""
        self.source_box.blockSignals(False)
        if sources:
            self._load_source(self.source_box.currentText())

    def _on_source_changed(self, source: str) -> None:
        self.current_path = self.wanted_path = ""
        self._select = ""
        self._load_source(source)

    def _load_source(self, source: str) -> None:
        self.current_source = source
        asyncio.get_event_loop().create_task(self._load_snapshots())

    async def _load_snapshots(self) -> None:
        source = self.current_source
        self.snapshot_list.clear()
        try:
            snapshots = await self.client.list_snapshots(source)
        except Exception as exc:  # noqa: BLE001
            log.error("could not list snapshots of %s: %s", source, exc)
            return
        if source != self.current_source:
            return  # another source was picked meanwhile
        self.snapshot_list.clear()
        self._snapshots = snapshots
        for snapshot in self._snapshots:
            self.snapshot_list.addItem(format_snapshot_label(snapshot["created"]))
        if self._snapshots:
            self.snapshot_list.setCurrentRow(0)

    def _on_snapshot_changed(self, row: int) -> None:
        if 0 <= row < len(self._snapshots):
            self.current_snapshot = self._snapshots[row]["name"]
            self.current_path = self.wanted_path
            asyncio.get_event_loop().create_task(self._load_tree())

    async def _load_tree(self) -> None:
        from PyQt6.QtCore import Qt
        from PyQt6.QtGui import QIcon
        from PyQt6.QtWidgets import QStyle, QTreeWidgetItem

        source, snapshot = self.current_source, self.current_snapshot
        self.tree.clear()
        while True:
            path = self.current_path
            self.path_label.setText("/" + path)
            try:
                entries = await self.client.browse(source, snapshot, path)
            except Exception as exc:  # noqa: BLE001
                log.error("browse failed: %s", exc)
                if not path or not is_missing_folder(exc) or (source, snapshot, path) != (
                    self.current_source, self.current_snapshot, self.current_path
                ):
                    return
                # The folder is newer than this snapshot (or was removed
                # since): show the nearest one that exists instead.
                self.current_path = parent_path(path)
                self._select = ""
                continue
            break
        if (source, snapshot, path) != (
            self.current_source, self.current_snapshot, self.current_path
        ):
            return  # the user moved on meanwhile
        self.tree.clear()
        style = self.widget.style()
        fallbacks = {
            "folder": style.standardIcon(QStyle.StandardPixmap.SP_DirIcon),
            "inode-symlink": style.standardIcon(QStyle.StandardPixmap.SP_FileLinkIcon),
        }
        for entry in sort_entries(entries):
            item = QTreeWidgetItem(
                [entry["name"], format_entry_size(entry), format_entry_modified(entry)]
            )
            item.setData(0, 0x0100, entry)
            icon_name = entry_icon_name(entry)
            if icon_name:
                item.setIcon(0, QIcon.fromTheme(icon_name, fallbacks[icon_name]))
            item.setTextAlignment(
                1, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
            )
            self.tree.addTopLevelItem(item)
            if self._select and entry["name"] == self._select:
                item.setSelected(True)
                self.tree.scrollToItem(item)

    def _on_open(self, item: object) -> None:
        entry = item.data(0, 0x0100)
        if entry and entry.get("type") == "dir":
            self.current_path = self.wanted_path = entry["path"]
            self._select = ""
            asyncio.get_event_loop().create_task(self._load_tree())

    def _on_up(self) -> None:
        self.current_path = self.wanted_path = parent_path(self.current_path)
        self._select = ""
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
