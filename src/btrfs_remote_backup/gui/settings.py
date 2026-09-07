"""Settings window.

Read-mostly in M2: it shows the effective configuration and lets the user change
the schedule (the one setting that is safe to change without the full wizard,
which lands in M4).  Everything else is displayed with a pointer to the config
file, so the GUI never silently disagrees with what the daemon is using.
"""

from __future__ import annotations

import asyncio
import logging

from .client import DBusBackupClient

log = logging.getLogger(__name__)

SCHEDULE_CHOICES = (
    ("Every hour", "hourly"),
    ("Once a day", "daily"),
    ("Manually only", "manual"),
)


def schedule_index(mode: str) -> int:
    """Combo-box index for a schedule mode."""
    for index, (_label, value) in enumerate(SCHEDULE_CHOICES):
        if value == mode:
            return index
    return 0


def describe_config(config: dict[str, str]) -> list[tuple[str, str]]:
    """Label/value rows for the summary form."""
    return [
        ("Destination", config.get("destination", "")),
        ("Host", config.get("host", "") or "—"),
        ("Snapshots kept at", config.get("snapshot_base", "")),
        ("Full sends", config.get("allow_full_send", "")),
        ("Notifications", config.get("notify", "")),
    ]


class SettingsWindow:  # pragma: no cover - requires a display
    def __init__(self, client: DBusBackupClient) -> None:
        from PyQt6.QtWidgets import (
            QComboBox,
            QFormLayout,
            QGroupBox,
            QLabel,
            QVBoxLayout,
            QWidget,
        )

        self.client = client
        self.widget = QWidget()
        self.widget.setWindowTitle("Backup Settings")
        self.widget.resize(520, 380)

        self.schedule_box = QComboBox()
        self.schedule_box.addItems([label for label, _ in SCHEDULE_CHOICES])
        self.schedule_box.currentIndexChanged.connect(self._on_schedule_changed)

        schedule_group = QGroupBox("Schedule")
        schedule_form = QFormLayout(schedule_group)
        schedule_form.addRow("Back up:", self.schedule_box)

        self.summary_group = QGroupBox("Configuration")
        self.summary_form = QFormLayout(self.summary_group)

        hint = QLabel(
            "Other options live in /etc/btrfs-remote-backup/config.toml. "
            "A full setup assistant arrives in a later release."
        )
        hint.setWordWrap(True)

        layout = QVBoxLayout(self.widget)
        layout.addWidget(schedule_group)
        layout.addWidget(self.summary_group)
        layout.addWidget(hint)
        layout.addStretch(1)

        self._loading = True
        asyncio.get_event_loop().create_task(self.reload())

    def show(self) -> None:
        self.widget.show()

    def raise_(self) -> None:
        self.widget.raise_()
        self.widget.activateWindow()

    async def reload(self) -> None:
        from PyQt6.QtWidgets import QLabel

        self._loading = True
        try:
            config = await self.client.get_config()
        except Exception as exc:  # noqa: BLE001
            log.error("could not read configuration: %s", exc)
            return
        self.schedule_box.setCurrentIndex(schedule_index(config.get("schedule", "hourly")))
        while self.summary_form.rowCount():
            self.summary_form.removeRow(0)
        for label, value in describe_config(config):
            self.summary_form.addRow(f"{label}:", QLabel(value))
        self._loading = False

    def _on_schedule_changed(self, index: int) -> None:
        if self._loading:
            return
        _label, mode = SCHEDULE_CHOICES[index]
        asyncio.get_event_loop().create_task(self._save_schedule(mode))

    async def _save_schedule(self, mode: str) -> None:
        from PyQt6.QtWidgets import QMessageBox

        try:
            await self.client._require().call_set_schedule(mode, "")
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self.widget, "Could not change schedule", str(exc))
