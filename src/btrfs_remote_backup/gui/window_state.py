"""Remember window geometry and column widths between GUI sessions.

Every window registers itself with :func:`remember_window`.  Its size,
position and the state of its table/tree headers (column widths, sort order)
are restored when it is created and saved when it is hidden or closed, and
once more when the application quits.  The values live in an INI file next
to the remembered setup values, in the user's own configuration directory.

On Plasma Wayland, clients cannot place their own windows, so only the size
is restored there; the compositor chooses the position.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

STATE_FILE_NAME = "gui-state.ini"


def state_file() -> Path:
    """``$XDG_CONFIG_HOME/btrfs-remote-backup/gui-state.ini``."""
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "btrfs-remote-backup" / STATE_FILE_NAME


def _settings() -> Any:
    from PyQt6.QtCore import QSettings

    path = state_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:  # pragma: no cover - read-only home
        log.debug("cannot create %s: %s", path.parent, exc)
    return QSettings(str(path), QSettings.Format.IniFormat)


@dataclass
class WindowState:  # pragma: no cover - requires a display
    """Saves and restores one window's geometry and header states."""

    widget: Any
    key: str
    headers: dict[str, Any] = field(default_factory=dict)
    restored_geometry: bool = False
    restored_headers: bool = False

    def restore(self) -> None:
        settings = _settings()
        geometry = settings.value(f"{self.key}/geometry")
        if geometry:
            self.restored_geometry = bool(self.widget.restoreGeometry(geometry))
        for name, header in self.headers.items():
            state = settings.value(f"{self.key}/header-{name}")
            if state and header.restoreState(state):
                self.restored_headers = True

    def save(self) -> None:
        try:
            settings = _settings()
            settings.setValue(f"{self.key}/geometry", self.widget.saveGeometry())
            for name, header in self.headers.items():
                settings.setValue(f"{self.key}/header-{name}", header.saveState())
            settings.sync()
        except RuntimeError:
            # The underlying C++ widget is already gone (application exit).
            pass


def remember_window(
    widget: Any, key: str, *, headers: dict[str, Any] | None = None
) -> WindowState:  # pragma: no cover - requires a display
    """Restore ``widget``'s saved state now and save it on hide/close/quit."""
    from PyQt6.QtCore import QEvent, QObject
    from PyQt6.QtWidgets import QApplication

    state = WindowState(widget, key, dict(headers or {}))
    state.restore()

    class _Saver(QObject):
        def eventFilter(self, obj, event):  # noqa: N802 - Qt API
            if event.type() in (QEvent.Type.Hide, QEvent.Type.Close):
                state.save()
            return False

    # Parented to the widget, so Qt keeps the filter alive as long as it.
    saver = _Saver(widget)
    widget.installEventFilter(saver)

    def save_if_visible() -> None:
        # Hidden windows were saved when they were hidden.
        try:
            if widget.isVisible():
                state.save()
        except RuntimeError:
            pass

    app = QApplication.instance()
    if app is not None:
        app.aboutToQuit.connect(save_if_visible)
    return state
