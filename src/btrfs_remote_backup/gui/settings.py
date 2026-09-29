"""Settings window.

Allows editing the complete /etc/btrfs-remote-backup/config.toml via tabbed GUI pages,
validating fields, testing the destination connection, and saving configuration.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from ..config import DEFAULT_CONFIG_PATH, Config, load_config, parse_config
from ..core.setup import test_destination_connection
from .client import DBusBackupClient

log = logging.getLogger(__name__)

SCHEDULE_CHOICES = (
    ("Every hour", "hourly"),
    ("Once a day", "daily"),
    ("Manually only", "manual"),
    ("Custom expression", "custom"),
)

ALLOW_FULL_SEND_CHOICES = (
    ("Ask when needed", "ask"),
    ("Always allow full send", "always"),
    ("Never full send", "never"),
)

NOTIFY_CHOICES = (
    ("Errors only", "errors"),
    ("All events", "all"),
    ("Never notify", "never"),
)

COMPRESSION_CHOICES = (
    ("Auto", "auto"),
    ("Zstd", "zstd"),
    ("None", "none"),
)


def schedule_index(mode: str) -> int:
    for index, (_label, value) in enumerate(SCHEDULE_CHOICES):
        if value == mode:
            return index
    return 0


def combo_index(choices: tuple[tuple[str, str], ...], value: str) -> int:
    for index, (_label, val) in enumerate(choices):
        if val == value:
            return index
    return 0


def describe_config(config: dict[str, str]) -> list[tuple[str, str]]:
    """Label/value rows for summary display."""
    return [
        ("Destination", config.get("destination", "")),
        ("Host", config.get("host", "") or "—"),
        ("Snapshots kept at", config.get("snapshot_base", "")),
        ("Full sends", config.get("allow_full_send", "")),
        ("Notifications", config.get("notify", "")),
    ]


class SettingsWindow:  # pragma: no cover - requires a display
    def __init__(
        self, client: DBusBackupClient | None = None, config_path: Path | None = None
    ) -> None:
        from PyQt6.QtWidgets import (
            QCheckBox,
            QComboBox,
            QDoubleSpinBox,
            QFormLayout,
            QGroupBox,
            QHBoxLayout,
            QLabel,
            QLineEdit,
            QPushButton,
            QSpinBox,
            QTableWidget,
            QTabWidget,
            QVBoxLayout,
            QWidget,
        )

        self.client = client
        self.config_path = config_path or DEFAULT_CONFIG_PATH

        self.widget = QWidget()
        self.widget.setWindowTitle("Backup Settings")
        self.widget.resize(650, 520)

        self.tab_widget = QTabWidget()

        # ---- Tab 1: Sources ----
        self.tab_sources = QWidget()
        sources_layout = QVBoxLayout(self.tab_sources)
        self.sources_table = QTableWidget(0, 3)
        self.sources_table.setHorizontalHeaderLabels(["Name", "Subvolume Path", "Enabled"])
        self.sources_table.horizontalHeader().setStretchLastSection(True)

        sources_btn_layout = QHBoxLayout()
        self.btn_add_source = QPushButton("Add Source")
        self.btn_remove_source = QPushButton("Remove Source")
        sources_btn_layout.addWidget(self.btn_add_source)
        sources_btn_layout.addWidget(self.btn_remove_source)
        sources_btn_layout.addStretch()

        sources_layout.addWidget(self.sources_table)
        sources_layout.addLayout(sources_btn_layout)

        self.btn_add_source.clicked.connect(self._on_add_source)
        self.btn_remove_source.clicked.connect(self._on_remove_source)

        # ---- Tab 2: Destination ----
        self.tab_dest = QWidget()
        dest_layout = QVBoxLayout(self.tab_dest)
        dest_form = QFormLayout()

        self.combo_dest_type = QComboBox()
        self.combo_dest_type.addItems(["ssh", "local"])
        self.combo_dest_type.currentTextChanged.connect(self._on_dest_type_changed)

        self.edit_dest_path = QLineEdit()
        self.btn_browse_dest_path = QPushButton("Browse…")
        self.btn_browse_dest_path.clicked.connect(self._on_browse_dest_path)
        dest_path_box = QHBoxLayout()
        dest_path_box.addWidget(self.edit_dest_path)
        dest_path_box.addWidget(self.btn_browse_dest_path)

        self.edit_dest_host = QLineEdit()
        self.spin_dest_port = QSpinBox()
        self.spin_dest_port.setRange(1, 65535)
        self.spin_dest_port.setValue(22)

        self.edit_dest_user = QLineEdit()
        self.edit_dest_key = QLineEdit()
        self.btn_browse_key = QPushButton("Browse…")
        self.btn_browse_key.clicked.connect(self._on_browse_key_path)
        key_box = QHBoxLayout()
        key_box.addWidget(self.edit_dest_key)
        key_box.addWidget(self.btn_browse_key)

        self.edit_dest_helper = QLineEdit()

        self.spin_bandwidth = QDoubleSpinBox()
        self.spin_bandwidth.setRange(0.0, 10000.0)
        self.spin_bandwidth.setSingleStep(0.5)
        self.spin_bandwidth.setSuffix(" MB/s (0 = unlimited)")

        self.lbl_bandwidth_hint = QLabel(
            "Limits transfer speed using 'pv' (0 = unlimited)."
        )
        self.lbl_bandwidth_hint.setStyleSheet("font-size: 8pt; color: gray;")

        self.combo_compression = QComboBox()
        self.combo_compression.addItems([label for label, _ in COMPRESSION_CHOICES])
        self.lbl_compression = QLabel("Compression:")

        dest_form.addRow("Type:", self.combo_dest_type)
        dest_form.addRow("Destination Path:", dest_path_box)
        dest_form.addRow("Remote Host:", self.edit_dest_host)
        dest_form.addRow("SSH Port:", self.spin_dest_port)
        dest_form.addRow("SSH User:", self.edit_dest_user)
        dest_form.addRow("SSH Key Path:", key_box)
        dest_form.addRow("Remote Helper Path:", self.edit_dest_helper)
        dest_form.addRow("Bandwidth Limit:", self.spin_bandwidth)
        dest_form.addRow("", self.lbl_bandwidth_hint)
        dest_form.addRow(self.lbl_compression, self.combo_compression)

        self.btn_test_conn = QPushButton("Check Connection & Remote Setup")
        self.btn_test_conn.clicked.connect(self._on_test_connection)

        dest_layout.addLayout(dest_form)
        dest_layout.addWidget(self.btn_test_conn)
        dest_layout.addStretch()

        # ---- Tab 3: Schedule & Behaviour ----
        self.tab_schedule = QWidget()
        sched_layout = QVBoxLayout(self.tab_schedule)

        sched_group = QGroupBox("Schedule")
        sched_form = QFormLayout(sched_group)

        self.combo_schedule = QComboBox()
        self.combo_schedule.addItems([label for label, _ in SCHEDULE_CHOICES])
        self.combo_schedule.currentIndexChanged.connect(self._on_schedule_changed)

        self.edit_custom_schedule = QLineEdit()
        self.edit_custom_schedule.setPlaceholderText("e.g. *-*-* 02,14:00:00")
        self.edit_custom_schedule.setEnabled(False)

        self.lbl_custom_hint = QLabel(
            "systemd OnCalendar format (e.g. *-*-* 02,14:00:00 or Mon,Fri 03:00)"
        )
        self.lbl_custom_hint.setStyleSheet("font-size: 8pt; color: gray;")

        self.chk_on_ac = QCheckBox("Run backups on AC power only")

        self.edit_require_network = QLineEdit("any")
        self.btn_select_network = QPushButton("Select Network…")
        self.btn_select_network.clicked.connect(self._on_select_network)
        network_box = QHBoxLayout()
        network_box.addWidget(self.edit_require_network)
        network_box.addWidget(self.btn_select_network)

        self.lbl_network_hint = QLabel(
            "Network requirement: 'any' (connected), 'offline' (allowed offline), or SSID name."
        )
        self.lbl_network_hint.setStyleSheet("font-size: 8pt; color: gray;")

        self.chk_skip_metered = QCheckBox("Skip backups on metered connections")

        sched_form.addRow("Mode:", self.combo_schedule)
        sched_form.addRow("Custom Expression:", self.edit_custom_schedule)
        sched_form.addRow("", self.lbl_custom_hint)
        sched_form.addRow("", self.chk_on_ac)
        sched_form.addRow("Required Network:", network_box)
        sched_form.addRow("", self.lbl_network_hint)
        sched_form.addRow("", self.chk_skip_metered)

        beh_group = QGroupBox("Behaviour")
        beh_form = QFormLayout(beh_group)

        self.combo_allow_full_send = QComboBox()
        self.combo_allow_full_send.addItems([label for label, _ in ALLOW_FULL_SEND_CHOICES])

        self.lbl_full_send_hint = QLabel(
            "Strategy when parent snapshot is missing: "
            "'ask' prompts user, 'always' falls back to full send, 'never' aborts."
        )
        self.lbl_full_send_hint.setStyleSheet("font-size: 8pt; color: gray;")

        self.combo_notify = QComboBox()
        self.combo_notify.addItems([label for label, _ in NOTIFY_CHOICES])

        beh_form.addRow("Full Send Strategy:", self.combo_allow_full_send)
        beh_form.addRow("", self.lbl_full_send_hint)
        beh_form.addRow("Notifications:", self.combo_notify)

        sched_layout.addWidget(sched_group)
        sched_layout.addWidget(beh_group)
        sched_layout.addStretch()

        # ---- Tab 4: Retention ----
        self.tab_retention = QWidget()
        ret_layout = QVBoxLayout(self.tab_retention)

        remote_group = QGroupBox("Remote Retention Policy (Number of snapshots to keep)")
        remote_form = QFormLayout(remote_group)

        self.spin_keep_all_hours = QSpinBox()
        self.spin_keep_all_hours.setRange(0, 87600)
        self.spin_keep_hourly = QSpinBox()
        self.spin_keep_hourly.setRange(0, 87600)
        self.spin_keep_daily = QSpinBox()
        self.spin_keep_daily.setRange(0, 3650)
        self.spin_keep_weekly = QSpinBox()
        self.spin_keep_weekly.setRange(0, 1040)
        self.spin_keep_monthly = QSpinBox()
        self.spin_keep_monthly.setRange(0, 1200)
        self.spin_keep_yearly = QSpinBox()
        self.spin_keep_yearly.setRange(0, 100)

        remote_form.addRow("All Snapshots Hours:", self.spin_keep_all_hours)
        remote_form.addRow("Hourly Snapshots:", self.spin_keep_hourly)
        remote_form.addRow("Daily Snapshots:", self.spin_keep_daily)
        remote_form.addRow("Weekly Snapshots:", self.spin_keep_weekly)
        remote_form.addRow("Monthly Snapshots:", self.spin_keep_monthly)
        remote_form.addRow("Yearly Snapshots:", self.spin_keep_yearly)

        local_group = QGroupBox("Local Retention Policy")
        local_form = QFormLayout(local_group)
        self.spin_keep_local_snapshots = QSpinBox()
        self.spin_keep_local_snapshots.setRange(1, 100)
        local_form.addRow("Local Parent Snapshots:", self.spin_keep_local_snapshots)

        ret_layout.addWidget(remote_group)
        ret_layout.addWidget(local_group)
        ret_layout.addStretch()

        # ---- Tab 5: Advanced & Paths ----
        self.tab_paths = QWidget()
        paths_layout = QVBoxLayout(self.tab_paths)
        paths_form = QFormLayout()

        self.edit_snapshot_base = QLineEdit()
        self.btn_browse_snapshot_base = QPushButton("Browse…")
        self.btn_browse_snapshot_base.clicked.connect(self._on_browse_snapshot_base)
        snapshot_box = QHBoxLayout()
        snapshot_box.addWidget(self.edit_snapshot_base)
        snapshot_box.addWidget(self.btn_browse_snapshot_base)

        self.edit_state_path = QLineEdit()
        self.btn_browse_state_path = QPushButton("Browse…")
        self.btn_browse_state_path.clicked.connect(self._on_browse_state_path)
        state_box = QHBoxLayout()
        state_box.addWidget(self.edit_state_path)
        state_box.addWidget(self.btn_browse_state_path)

        self.edit_lock_path = QLineEdit()
        self.btn_browse_lock_path = QPushButton("Browse…")
        self.btn_browse_lock_path.clicked.connect(self._on_browse_lock_path)
        lock_box = QHBoxLayout()
        lock_box.addWidget(self.edit_lock_path)
        lock_box.addWidget(self.btn_browse_lock_path)

        paths_form.addRow("Snapshot Base Path:", snapshot_box)
        paths_form.addRow("State Database Path:", state_box)
        paths_form.addRow("Lock File Path:", lock_box)

        paths_layout.addLayout(paths_form)
        paths_layout.addStretch()

        # Add tabs
        self.tab_widget.addTab(self.tab_sources, "Sources")
        self.tab_widget.addTab(self.tab_dest, "Destination")
        self.tab_widget.addTab(self.tab_schedule, "Schedule & Behaviour")
        self.tab_widget.addTab(self.tab_retention, "Retention")
        self.tab_widget.addTab(self.tab_paths, "Paths & Advanced")

        # Bottom Buttons
        bottom_layout = QHBoxLayout()
        self.btn_save = QPushButton("Save Settings")
        self.btn_reload = QPushButton("Reload")
        self.btn_close = QPushButton("Close")

        self.btn_save.clicked.connect(self._on_save)
        self.btn_reload.clicked.connect(self._on_reload)
        self.btn_close.clicked.connect(self.widget.close)

        bottom_layout.addWidget(self.btn_save)
        bottom_layout.addWidget(self.btn_reload)
        bottom_layout.addStretch()
        bottom_layout.addWidget(self.btn_close)

        main_layout = QVBoxLayout(self.widget)
        main_layout.addWidget(self.tab_widget)
        main_layout.addLayout(bottom_layout)

        self._loading = False
        asyncio.get_event_loop().create_task(self.reload())

    def show(self) -> None:
        self.widget.show()

    def raise_(self) -> None:
        self.widget.raise_()
        self.widget.activateWindow()

    def _on_dest_type_changed(self, dest_type: str) -> None:
        is_ssh = dest_type == "ssh"
        self.edit_dest_host.setEnabled(is_ssh)
        self.spin_dest_port.setEnabled(is_ssh)
        self.edit_dest_user.setEnabled(is_ssh)
        self.edit_dest_key.setEnabled(is_ssh)
        self.btn_browse_key.setEnabled(is_ssh)
        self.edit_dest_helper.setEnabled(is_ssh)
        self.combo_compression.setEnabled(is_ssh)
        self.lbl_compression.setEnabled(is_ssh)

    def _on_browse_dest_path(self) -> None:
        from PyQt6.QtWidgets import QFileDialog

        if self.combo_dest_type.currentText() == "local":
            dir_path = QFileDialog.getExistingDirectory(self.widget, "Select Destination Directory")
            if dir_path:
                self.edit_dest_path.setText(dir_path)

    def _on_browse_key_path(self) -> None:
        from PyQt6.QtWidgets import QFileDialog

        file_path, _ = QFileDialog.getOpenFileName(self.widget, "Select SSH Key File")
        if file_path:
            self.edit_dest_key.setText(file_path)

    def _on_browse_snapshot_base(self) -> None:
        from PyQt6.QtWidgets import QFileDialog

        dir_path = QFileDialog.getExistingDirectory(self.widget, "Select Snapshot Base Directory")
        if dir_path:
            self.edit_snapshot_base.setText(dir_path)

    def _on_browse_state_path(self) -> None:
        from PyQt6.QtWidgets import QFileDialog

        file_path, _ = QFileDialog.getSaveFileName(self.widget, "Select State Database File")
        if file_path:
            self.edit_state_path.setText(file_path)

    def _on_browse_lock_path(self) -> None:
        from PyQt6.QtWidgets import QFileDialog

        file_path, _ = QFileDialog.getSaveFileName(self.widget, "Select Lock File")
        if file_path:
            self.edit_lock_path.setText(file_path)

    def _on_select_network(self) -> None:
        from PyQt6.QtWidgets import QInputDialog

        items = ["any", "offline"]
        # Attempt to scan or list available SSIDs using nmcli / iwgetid
        try:
            import subprocess

            res = subprocess.run(
                ["nmcli", "-t", "-f", "SSID", "dev", "wifi"],
                capture_output=True,
                text=True,
                timeout=3,
            )
            if res.returncode == 0:
                ssids = [s.strip() for s in res.stdout.splitlines() if s.strip()]
                for ssid in ssids:
                    if ssid not in items:
                        items.append(ssid)
        except Exception as exc:  # noqa: BLE001
            log.debug("could not scan SSIDs via nmcli: %s", exc)

        item, ok = QInputDialog.getItem(
            self.widget,
            "Select Required Network",
            "Choose 'any', 'offline', or a specific Wi-Fi SSID:",
            items,
            0,
            True,
        )
        if ok and item.strip():
            self.edit_require_network.setText(item.strip())

    def _on_schedule_changed(self, index: int) -> None:
        _label, mode = SCHEDULE_CHOICES[index]
        self.edit_custom_schedule.setEnabled(mode == "custom")

    def _on_add_source(self) -> None:
        from PyQt6.QtWidgets import QCheckBox, QFileDialog, QMessageBox, QTableWidgetItem

        dir_path = QFileDialog.getExistingDirectory(
            self.widget, "Select Btrfs Subvolume Directory for Source"
        )
        if not dir_path:
            return

        from pathlib import Path

        p = Path(dir_path)

        # Validate that path is Btrfs subvolume / filesystem
        from ..core.runner import Runner
        from ..core.setup import _check_is_btrfs

        if not _check_is_btrfs(p, Runner()):
            QMessageBox.warning(
                self.widget,
                "Invalid Subvolume",
                f"The selected path '{dir_path}' is not on a Btrfs filesystem.",
            )
            return

        # Check if the path is the root of a Btrfs subvolume (inode 256)
        try:
            is_subvol_root = (p.stat().st_ino == 256)
        except OSError:
            is_subvol_root = False

        if not is_subvol_root and p != Path("/"):
            QMessageBox.warning(
                self.widget,
                "Invalid Subvolume Root",
                f"The selected path '{dir_path}' is not the root of a Btrfs subvolume.",
            )
            return

        source_name = "root" if p == Path("/") else p.name
        row = self.sources_table.rowCount()
        self.sources_table.insertRow(row)
        self.sources_table.setItem(row, 0, QTableWidgetItem(source_name))
        self.sources_table.setItem(row, 1, QTableWidgetItem(str(p)))
        chk = QCheckBox()
        chk.setChecked(True)
        self.sources_table.setCellWidget(row, 2, chk)

    def _on_remove_source(self) -> None:
        row = self.sources_table.currentRow()
        if row >= 0:
            self.sources_table.removeRow(row)

    async def reload(self) -> None:
        self._on_reload()

    def _on_reload(self) -> None:
        from PyQt6.QtWidgets import QCheckBox, QTableWidgetItem

        self._loading = True
        try:
            config = load_config(self.config_path)
        except Exception as exc:  # noqa: BLE001
            log.error("Could not load config file %s: %s", self.config_path, exc)
            config = Config()

        # Populate Sources
        self.sources_table.setRowCount(0)
        for src in config.sources:
            row = self.sources_table.rowCount()
            self.sources_table.insertRow(row)
            self.sources_table.setItem(row, 0, QTableWidgetItem(src.name))
            path_item = QTableWidgetItem(str(src.subvolume))
            from PyQt6.QtCore import Qt

            path_item.setFlags(path_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.sources_table.setItem(row, 1, path_item)
            chk = QCheckBox()
            chk.setChecked(src.enabled)
            self.sources_table.setCellWidget(row, 2, chk)

        # Populate Destination
        dest = config.destination
        self.combo_dest_type.setCurrentText(dest.type)
        self.edit_dest_path.setText(str(dest.path))
        self.edit_dest_host.setText(dest.host or "")
        self.spin_dest_port.setValue(dest.port)
        self.edit_dest_user.setText(dest.user or "")
        self.edit_dest_key.setText(str(dest.key) if dest.key else "")
        self.edit_dest_helper.setText(dest.helper or "")
        self.spin_bandwidth.setValue(round(dest.bandwidth_limit_kbps / 1024.0, 2))
        self.combo_compression.setCurrentIndex(combo_index(COMPRESSION_CHOICES, dest.compression))
        self._on_dest_type_changed(dest.type)

        # Populate Schedule & Behaviour
        sched = config.schedule
        self.combo_schedule.setCurrentIndex(schedule_index(sched.mode))
        self.edit_custom_schedule.setText(sched.custom or "")
        self.chk_on_ac.setChecked(sched.on_ac_only)
        self.edit_require_network.setText(sched.require_network)
        self.chk_skip_metered.setChecked(sched.skip_if_metered)
        self._on_schedule_changed(self.combo_schedule.currentIndex())

        beh = config.behaviour
        self.combo_allow_full_send.setCurrentIndex(
            combo_index(ALLOW_FULL_SEND_CHOICES, beh.allow_full_send)
        )
        self.combo_notify.setCurrentIndex(combo_index(NOTIFY_CHOICES, beh.notify))

        # Populate Retention
        ret = config.retention
        self.spin_keep_all_hours.setValue(ret.keep_all_hours)
        self.spin_keep_hourly.setValue(ret.keep_hourly)
        self.spin_keep_daily.setValue(ret.keep_daily)
        self.spin_keep_weekly.setValue(ret.keep_weekly)
        self.spin_keep_monthly.setValue(ret.keep_monthly)
        self.spin_keep_yearly.setValue(ret.keep_yearly)

        self.spin_keep_local_snapshots.setValue(config.local_retention.keep_snapshots)

        # Populate Paths
        self.edit_snapshot_base.setText(str(config.snapshot_base))
        self.edit_state_path.setText(str(config.state_path))
        self.edit_lock_path.setText(str(config.lock_path))

        self._loading = False

    def build_config_dict(self) -> dict[str, Any]:
        from PyQt6.QtWidgets import QCheckBox

        # Collect sources
        sources = []
        for row in range(self.sources_table.rowCount()):
            name_item = self.sources_table.item(row, 0)
            subvol_item = self.sources_table.item(row, 1)
            chk_widget = self.sources_table.cellWidget(row, 2)
            enabled = chk_widget.isChecked() if isinstance(chk_widget, QCheckBox) else True
            sources.append(
                {
                    "name": name_item.text().strip() if name_item else "",
                    "subvolume": subvol_item.text().strip() if subvol_item else "",
                    "enabled": enabled,
                }
            )

        dest_type = self.combo_dest_type.currentText()
        user_val = self.edit_dest_user.text().strip()
        key_val = self.edit_dest_key.text().strip()
        helper_val = self.edit_dest_helper.text().strip()

        dest = {
            "type": dest_type,
            "path": self.edit_dest_path.text().strip(),
            "host": self.edit_dest_host.text().strip() if dest_type == "ssh" else None,
            "port": self.spin_dest_port.value() if dest_type == "ssh" else 22,
            "user": user_val if dest_type == "ssh" and user_val else None,
            "key": key_val if dest_type == "ssh" and key_val else None,
            "helper": helper_val if dest_type == "ssh" and helper_val else None,
            "bandwidth_limit_kbps": int(round(self.spin_bandwidth.value() * 1024.0)),
            "compression": COMPRESSION_CHOICES[self.combo_compression.currentIndex()][1],
        }

        mode = SCHEDULE_CHOICES[self.combo_schedule.currentIndex()][1]
        sched = {
            "mode": mode,
            "custom": self.edit_custom_schedule.text().strip() if mode == "custom" else None,
            "on_ac_only": self.chk_on_ac.isChecked(),
            "require_network": self.edit_require_network.text().strip(),
            "skip_if_metered": self.chk_skip_metered.isChecked(),
        }

        beh = {
            "allow_full_send": ALLOW_FULL_SEND_CHOICES[
                self.combo_allow_full_send.currentIndex()
            ][1],
            "notify": NOTIFY_CHOICES[self.combo_notify.currentIndex()][1],
        }

        retention = {
            "keep_all_hours": self.spin_keep_all_hours.value(),
            "keep_hourly": self.spin_keep_hourly.value(),
            "keep_daily": self.spin_keep_daily.value(),
            "keep_weekly": self.spin_keep_weekly.value(),
            "keep_monthly": self.spin_keep_monthly.value(),
            "keep_yearly": self.spin_keep_yearly.value(),
        }

        local_retention = {
            "keep_snapshots": self.spin_keep_local_snapshots.value(),
        }

        paths = {
            "snapshot_base": self.edit_snapshot_base.text().strip(),
            "state": self.edit_state_path.text().strip(),
            "lock": self.edit_lock_path.text().strip(),
        }

        return {
            "version": 1,
            "sources": sources,
            "destination": dest,
            "schedule": sched,
            "behaviour": beh,
            "retention": retention,
            "local_retention": local_retention,
            "paths": paths,
        }

    def _on_test_connection(self) -> None:
        from PyQt6.QtWidgets import QMessageBox

        config_dict = self.build_config_dict()
        try:
            cfg = parse_config(config_dict)
            test_destination_connection(cfg.destination)
            QMessageBox.information(
                self.widget,
                "Connection Successful",
                "Destination is reachable and remote setup is verified!",
            )
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(
                self.widget, "Connection Check Failed", str(exc)
            )

    def _on_save(self) -> None:
        from PyQt6.QtWidgets import QMessageBox

        from ..core.setup import render_config_toml
        from .auth_helper import write_file_privileged

        config_dict = self.build_config_dict()
        try:
            parse_config(config_dict)
            toml_str = render_config_toml(config_dict)
            write_file_privileged(str(self.config_path), toml_str)

            if self.client and self.client.connected:
                mode = config_dict["schedule"]["mode"]
                custom = config_dict["schedule"].get("custom") or ""
                asyncio.get_event_loop().create_task(
                    self.client._require().call_set_schedule(mode, custom)
                )
            QMessageBox.information(
                self.widget,
                "Settings Saved",
                f"Configuration successfully saved to {self.config_path}.",
            )
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(
                self.widget, "Invalid Configuration", f"Cannot save configuration:\n{exc}"
            )
