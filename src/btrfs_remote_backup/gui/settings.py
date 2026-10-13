"""Settings window.

Allows editing the complete /etc/btrfs-remote-backup/config.toml via tabbed GUI pages,
validating fields, testing the destination connection, and saving configuration.
"""

from __future__ import annotations

import asyncio
import logging
import tomllib
from pathlib import Path
from typing import Any

from ..config import DEFAULT_CONFIG_PATH, Config, parse_config
from ..core.setup import check_subvolume_warnings, test_destination_connection
from ..i18n import LANGUAGE_CHOICES, LANGUAGE_NAMES, N_, _, localized
from ..journal import audited
from .client import DBusBackupClient

log = logging.getLogger(__name__)

#: Red mark for path fields that fail on-the-fly validation.
PATH_INVALID_STYLE = (
    "border: 1px solid #da4453; background-color: rgba(218, 68, 83, 0.12);"
)


def path_problem(text: str, kind: str, must_exist: bool = True) -> str | None:
    """Validate a local path field, returning a human-readable problem or None.

    ``kind`` is ``"dir"`` or ``"file"``.  With ``must_exist=False`` (state
    database, lock file) a not-yet-existing path is fine as long as its
    parent directory exists, because the daemon creates it on first use.
    """
    text = text.strip()
    if not text:
        return None
    path = Path(text).expanduser()
    if not path.is_absolute():
        return _("Path must be absolute.")
    if path.exists():
        if kind == "dir" and not path.is_dir():
            return _("Not a directory: {path}").format(path=text)
        if kind == "file" and not path.is_file():
            return _("Not a file: {path}").format(path=text)
        return None
    if must_exist:
        return _("Path does not exist: {path}").format(path=text)
    parent = path.parent
    if not parent.exists():
        return _("Parent directory does not exist: {path}").format(path=parent)
    if not parent.is_dir():
        return _("Parent path is not a directory: {path}").format(path=parent)
        return None


# Labels are marked with N_ and translated where the combo boxes are filled.
SCHEDULE_CHOICES = (
    (N_("Every hour"), "hourly"),
    (N_("Once a day"), "daily"),
    (N_("Manually only"), "manual"),
    (N_("Custom expression"), "custom"),
)

ALLOW_FULL_SEND_CHOICES = (
    (N_("Ask when needed"), "ask"),
    (N_("Always allow full send"), "always"),
    (N_("Never full send"), "never"),
)

NOTIFY_CHOICES = (
    (N_("Errors only"), "errors"),
    (N_("All events"), "all"),
    (N_("Never notify"), "never"),
)

COMPRESSION_CHOICES = (
    (N_("Auto"), "auto"),
    ("Zstd", "zstd"),
    (N_("None"), "none"),
)


def language_labels() -> list[str]:
    """Combo box labels for :data:`LANGUAGE_CHOICES`, in that order.

    Language names stay in their own language so they can be found whatever
    the interface currently speaks.
    """
    return [
        _("Automatic (system language)") if value == "auto" else LANGUAGE_NAMES[value]
        for value in LANGUAGE_CHOICES
    ]


def choice_labels(choices: tuple[tuple[str, str], ...]) -> list[str]:
    return [_(label) for label, _value in choices]


def list_wifi_ssids(
    run: Any | None = None, sleep: Any | None = None, attempts: int = 6
) -> list[str]:
    """List Wi-Fi SSIDs through NetworkManager (``nmcli``).

    ``nmcli dev wifi`` with its default ``--rescan auto`` can block on an
    initial scan long enough to time out, and a cold cache returns nothing at
    all -- which is why a first click used to show an empty list.  The cached
    list is therefore read first with ``--rescan no``; only when it is empty
    is a scan triggered and the cached list polled until results appear.
    Never raises; a failed scan yields an empty list.
    """
    import subprocess
    import time

    run = run or subprocess.run
    sleep = sleep or time.sleep

    def cached() -> list[str]:
        res = run(
            ["nmcli", "-t", "-f", "SSID", "dev", "wifi", "list", "--rescan", "no"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode != 0:
            return []
        return [s.strip() for s in res.stdout.splitlines() if s.strip()]

    try:
        ssids = cached()
        if ssids:
            return list(dict.fromkeys(ssids))
        # Cold cache: kick off a scan, then poll the cached list for results.
        run(
            ["nmcli", "device", "wifi", "rescan"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        for _attempt in range(max(attempts, 1)):
            sleep(1.5)
            ssids = cached()
            if ssids:
                return list(dict.fromkeys(ssids))
    except Exception as exc:  # noqa: BLE001 - the dialog degrades to "any"/"offline"
        log.debug("could not list SSIDs via nmcli: %s", exc)
    return []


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


class DestinationPaths:
    """The destination path of each type, as edited in the settings window.

    The configuration stores one path per type (``remote_path`` for SSH,
    ``local_path`` for a local disk).  The window has a single path field, so
    switching the type swaps its text: the old type's value is kept and the
    new type's value is shown.
    """

    def __init__(self, dest_type: str = "ssh", paths: dict[str, str] | None = None) -> None:
        self.type = dest_type
        self.paths = {"ssh": "", "local": "", **(paths or {})}

    @classmethod
    def from_destination(cls, destination: Any) -> DestinationPaths:
        remote = destination.remote_path
        local = destination.local_path
        return cls(
            destination.type,
            {"ssh": str(remote) if remote else "", "local": str(local) if local else ""},
        )

    def switch(self, new_type: str, current_text: str) -> str:
        """Store ``current_text`` for the old type; return the new type's path."""
        self.paths[self.type] = current_text
        self.type = new_type
        return self.paths.get(new_type, "")

    def as_dict(self, current_text: str) -> dict[str, str | None]:
        """``path``/``other_path`` in :func:`render_config_toml`'s shape."""
        self.paths[self.type] = current_text
        other = "local" if self.type == "ssh" else "ssh"
        return {"path": current_text, "other_path": self.paths.get(other) or None}


def describe_config(config: dict[str, str]) -> list[tuple[str, str]]:
    """Label/value rows for summary display."""
    return [
        (_("Destination"), config.get("destination", "")),
        (_("Host"), config.get("host", "") or "—"),
        (_("Snapshots kept at"), config.get("snapshot_base", "")),
        (_("Full sends"), config.get("allow_full_send", "")),
        (_("Notifications"), config.get("notify", "")),
    ]


def has_unsaved_changes(
    baseline: dict[str, Any] | None, current: dict[str, Any]
) -> bool:
    """True when the form differs from what was last loaded or saved.

    ``baseline`` is ``None`` while the configuration is still loading; there
    is nothing the user could have changed yet.
    """
    return baseline is not None and baseline != current


class SettingsWindow:  # pragma: no cover - requires a display
    def __init__(
        self,
        client: DBusBackupClient | None = None,
        config_path: Path | None = None,
        on_language_changed: Any | None = None,
    ) -> None:
        from PyQt6.QtCore import Qt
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
        # Called with the new ``language`` setting after it was saved, so the
        # tray can switch its own language.
        self.on_language_changed = on_language_changed

        self.widget = QWidget()
        self.widget.setWindowTitle(_("Backup Settings"))
        self.widget.resize(650, 520)

        self.tab_widget = QTabWidget()

        # ---- Tab 1: Sources ----
        self.tab_sources = QWidget()
        sources_layout = QVBoxLayout(self.tab_sources)
        self.sources_table = QTableWidget(0, 4)
        self.sources_table.setHorizontalHeaderLabels(
            [_("Name"), _("Subvolume Path"), _("Enabled"), _("Warnings")]
        )
        self.sources_table.horizontalHeader().setStretchLastSection(True)

        sources_btn_layout = QHBoxLayout()
        self.btn_add_source = QPushButton(_("Add Source"))
        self.btn_remove_source = QPushButton(_("Remove Source"))
        self.btn_recheck_sources = QPushButton(_("Recheck Warnings"))
        sources_btn_layout.addWidget(self.btn_add_source)
        sources_btn_layout.addWidget(self.btn_remove_source)
        sources_btn_layout.addWidget(self.btn_recheck_sources)
        sources_btn_layout.addStretch()

        sources_layout.addWidget(self.sources_table)
        sources_layout.addLayout(sources_btn_layout)

        self.btn_add_source.clicked.connect(self._on_add_source)
        self.btn_remove_source.clicked.connect(self._on_remove_source)
        self.btn_recheck_sources.clicked.connect(self._recheck_source_warnings)

        # ---- Tab 2: Destination ----
        self.tab_dest = QWidget()
        dest_layout = QVBoxLayout(self.tab_dest)
        dest_form = QFormLayout()

        self.combo_dest_type = QComboBox()
        self.combo_dest_type.addItems(["ssh", "local"])
        self.combo_dest_type.currentTextChanged.connect(self._on_dest_type_changed)

        self.edit_dest_path = QLineEdit()
        self.btn_browse_dest_path = QPushButton(_("Browse…"))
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
        self.btn_browse_key = QPushButton(_("Browse…"))
        self.btn_browse_key.clicked.connect(self._on_browse_key_path)
        key_box = QHBoxLayout()
        key_box.addWidget(self.edit_dest_key)
        key_box.addWidget(self.btn_browse_key)

        self.spin_bandwidth = QDoubleSpinBox()
        self.spin_bandwidth.setRange(0.0, 10000.0)
        self.spin_bandwidth.setSingleStep(0.5)
        self.spin_bandwidth.setSuffix(_(" MB/s (0 = unlimited)"))

        self.lbl_bandwidth_hint = QLabel(
            _("Limits transfer speed using 'pv' (0 = unlimited).")
        )
        self.lbl_bandwidth_hint.setStyleSheet("font-size: 8pt; color: gray;")

        self.combo_compression = QComboBox()
        self.combo_compression.addItems(choice_labels(COMPRESSION_CHOICES))
        self.lbl_compression = QLabel(_("Compression:"))

        dest_form.addRow(_("Type:"), self.combo_dest_type)
        dest_form.addRow(_("Destination Path:"), dest_path_box)
        dest_form.addRow(_("Remote Host:"), self.edit_dest_host)
        dest_form.addRow(_("SSH Port:"), self.spin_dest_port)
        dest_form.addRow(_("SSH User:"), self.edit_dest_user)
        dest_form.addRow(_("SSH Key Path:"), key_box)
        dest_form.addRow(_("Bandwidth Limit:"), self.spin_bandwidth)
        dest_form.addRow("", self.lbl_bandwidth_hint)
        dest_form.addRow(self.lbl_compression, self.combo_compression)

        self.btn_test_conn = QPushButton(_("Check Connection"))
        self.btn_test_conn.clicked.connect(self._on_test_connection)

        self.btn_remote_setup = QPushButton(_("Run Remote Setup Wizard…"))
        self.btn_remote_setup.setToolTip(
            _("Guided remote setup: install the receiver on the destination with "
            "an administrator SSH account, then update this configuration with "
            "the values that worked (same flow as 'btrfs-remote-backup setup').")
        )
        self.btn_remote_setup.clicked.connect(self._on_remote_setup)

        dest_btn_layout = QHBoxLayout()
        dest_btn_layout.addWidget(self.btn_remote_setup)
        dest_btn_layout.addWidget(self.btn_test_conn)
        dest_btn_layout.addStretch()

        dest_layout.addLayout(dest_form)
        dest_layout.addLayout(dest_btn_layout)
        dest_layout.addStretch()

        # ---- Tab 3: Schedule & Behaviour ----
        self.tab_schedule = QWidget()
        sched_layout = QVBoxLayout(self.tab_schedule)

        sched_group = QGroupBox(_("Schedule"))
        sched_form = QFormLayout(sched_group)

        self.combo_schedule = QComboBox()
        self.combo_schedule.addItems(choice_labels(SCHEDULE_CHOICES))
        self.combo_schedule.currentIndexChanged.connect(self._on_schedule_changed)

        self.edit_custom_schedule = QLineEdit()
        self.edit_custom_schedule.setPlaceholderText("e.g. *-*-* 02,14:00:00")
        self.edit_custom_schedule.setEnabled(False)

        self.lbl_custom_hint = QLabel(
            _("systemd OnCalendar format (e.g. *-*-* 02,14:00:00 or Mon,Fri 03:00)")
        )
        self.lbl_custom_hint.setStyleSheet("font-size: 8pt; color: gray;")

        self.chk_on_ac = QCheckBox(_("Run backups on AC power only"))

        self.edit_require_network = QLineEdit("any")
        self.btn_select_network = QPushButton(_("Select Network…"))
        self.btn_select_network.clicked.connect(self._on_select_network)
        network_box = QHBoxLayout()
        network_box.addWidget(self.edit_require_network)
        network_box.addWidget(self.btn_select_network)

        self.lbl_network_hint = QLabel(
            _("Network requirement: 'any' (connected), 'offline' (allowed offline), or SSID name.")
        )
        self.lbl_network_hint.setStyleSheet("font-size: 8pt; color: gray;")

        self.chk_skip_metered = QCheckBox(_("Skip backups on metered connections"))

        sched_form.addRow(_("Mode:"), self.combo_schedule)
        sched_form.addRow(_("Custom Expression:"), self.edit_custom_schedule)
        sched_form.addRow("", self.lbl_custom_hint)
        sched_form.addRow("", self.chk_on_ac)
        sched_form.addRow(_("Required Network:"), network_box)
        sched_form.addRow("", self.lbl_network_hint)
        sched_form.addRow("", self.chk_skip_metered)

        beh_group = QGroupBox(_("Behaviour"))
        beh_form = QFormLayout(beh_group)

        self.combo_allow_full_send = QComboBox()
        self.combo_allow_full_send.addItems(choice_labels(ALLOW_FULL_SEND_CHOICES))

        self.lbl_full_send_hint = QLabel(
            _("Strategy when parent snapshot is missing: "
            "'ask' prompts user, 'always' falls back to full send, 'never' aborts.")
        )
        self.lbl_full_send_hint.setStyleSheet("font-size: 8pt; color: gray;")

        self.combo_notify = QComboBox()
        self.combo_notify.addItems(choice_labels(NOTIFY_CHOICES))

        self.combo_language = QComboBox()
        self.combo_language.addItems(language_labels())
        self.lbl_language_hint = QLabel(
            _(
                "Used by the tray, all windows, the command line and notifications. "
                "Log messages stay English. Windows that are open keep their "
                "language until they are opened again."
            )
        )
        self.lbl_language_hint.setWordWrap(True)
        self.lbl_language_hint.setStyleSheet("font-size: 8pt; color: gray;")

        beh_form.addRow(_("Full Send Strategy:"), self.combo_allow_full_send)
        beh_form.addRow("", self.lbl_full_send_hint)
        beh_form.addRow(_("Notifications:"), self.combo_notify)
        beh_form.addRow(_("Language:"), self.combo_language)
        beh_form.addRow("", self.lbl_language_hint)

        sched_layout.addWidget(sched_group)
        sched_layout.addWidget(beh_group)
        sched_layout.addStretch()

        # ---- Tab 4: Retention ----
        self.tab_retention = QWidget()
        ret_layout = QVBoxLayout(self.tab_retention)

        remote_group = QGroupBox(_("Remote Retention Policy (Number of snapshots to keep)"))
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

        remote_form.addRow(_("All Snapshots Hours:"), self.spin_keep_all_hours)
        remote_form.addRow(_("Hourly Snapshots:"), self.spin_keep_hourly)
        remote_form.addRow(_("Daily Snapshots:"), self.spin_keep_daily)
        remote_form.addRow(_("Weekly Snapshots:"), self.spin_keep_weekly)
        remote_form.addRow(_("Monthly Snapshots:"), self.spin_keep_monthly)
        remote_form.addRow(_("Yearly Snapshots:"), self.spin_keep_yearly)

        local_group = QGroupBox(_("Local Retention Policy"))
        local_form = QFormLayout(local_group)
        self.spin_keep_local_snapshots = QSpinBox()
        self.spin_keep_local_snapshots.setRange(1, 100)
        local_form.addRow(_("Local Parent Snapshots:"), self.spin_keep_local_snapshots)

        ret_layout.addWidget(remote_group)
        ret_layout.addWidget(local_group)
        ret_layout.addStretch()

        # ---- Tab 5: Advanced & Paths ----
        self.tab_paths = QWidget()
        paths_layout = QVBoxLayout(self.tab_paths)
        paths_form = QFormLayout()

        self.edit_snapshot_base = QLineEdit()
        self.btn_browse_snapshot_base = QPushButton(_("Browse…"))
        self.btn_browse_snapshot_base.clicked.connect(self._on_browse_snapshot_base)
        snapshot_box = QHBoxLayout()
        snapshot_box.addWidget(self.edit_snapshot_base)
        snapshot_box.addWidget(self.btn_browse_snapshot_base)

        self.edit_state_path = QLineEdit()
        self.btn_browse_state_path = QPushButton(_("Browse…"))
        self.btn_browse_state_path.clicked.connect(self._on_browse_state_path)
        state_box = QHBoxLayout()
        state_box.addWidget(self.edit_state_path)
        state_box.addWidget(self.btn_browse_state_path)

        self.edit_lock_path = QLineEdit()
        self.btn_browse_lock_path = QPushButton(_("Browse…"))
        self.btn_browse_lock_path.clicked.connect(self._on_browse_lock_path)
        lock_box = QHBoxLayout()
        lock_box.addWidget(self.edit_lock_path)
        lock_box.addWidget(self.btn_browse_lock_path)

        paths_form.addRow(_("Snapshot Base Path:"), snapshot_box)
        paths_form.addRow(_("State Database Path:"), state_box)
        paths_form.addRow(_("Lock File Path:"), lock_box)

        paths_layout.addLayout(paths_form)
        paths_layout.addStretch()

        # ---- On-the-fly validation of local paths ----
        # The remote destination path is checked by the receiver; it cannot
        # be validated against the local filesystem.
        self.edit_dest_path.textChanged.connect(lambda _t: self._validate_dest_path())
        self.edit_dest_key.textChanged.connect(lambda _t: self._validate_key_path())
        # The snapshot base must exist (it should live on a mounted disk);
        # state DB and lock file are created by the daemon on first use, so
        # they only need an existing parent directory.
        self.edit_snapshot_base.textChanged.connect(
            lambda _t: self._validate_field(self.edit_snapshot_base, "dir", must_exist=True)
        )
        self.edit_state_path.textChanged.connect(
            lambda _t: self._validate_field(self.edit_state_path, "file", must_exist=False)
        )
        self.edit_lock_path.textChanged.connect(
            lambda _t: self._validate_field(self.edit_lock_path, "file", must_exist=False)
        )

        # Add tabs
        self.tab_widget.addTab(self.tab_sources, _("Sources"))
        self.tab_widget.addTab(self.tab_dest, _("Destination"))
        self.tab_widget.addTab(self.tab_schedule, _("Schedule & Behaviour"))
        self.tab_widget.addTab(self.tab_retention, _("Retention"))
        self.tab_widget.addTab(self.tab_paths, _("Paths & Advanced"))

        # Bottom Buttons
        bottom_layout = QHBoxLayout()
        self.btn_save = QPushButton(_("Save Settings"))
        self.btn_reload = QPushButton(_("Reload"))
        self.btn_close = QPushButton(_("Close"))

        self.btn_save.clicked.connect(self._on_save)
        self.btn_reload.clicked.connect(self._on_reload)
        self.btn_close.clicked.connect(self.widget.close)

        bottom_layout.addWidget(self.btn_save)
        bottom_layout.addWidget(self.btn_reload)
        bottom_layout.addStretch()
        bottom_layout.addWidget(self.btn_close)

        # Shown when the configuration could not be read; saving is blocked
        # then, because it would overwrite the real file with defaults.
        self.lbl_load_error = QLabel()
        self.lbl_load_error.setWordWrap(True)
        self.lbl_load_error.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.lbl_load_error.setStyleSheet(
            "color: #b00020; background: #fce8ea; border: 1px solid #b00020; "
            "border-radius: 4px; padding: 6px;"
        )
        self.lbl_load_error.setVisible(False)

        main_layout = QVBoxLayout(self.widget)
        main_layout.addWidget(self.lbl_load_error)
        main_layout.addWidget(self.tab_widget)
        main_layout.addLayout(bottom_layout)

        self._loading = False
        self._dest_paths = DestinationPaths()
        self._loaded_config: Config | None = None
        # The form as last loaded or saved; closing with a different form
        # asks whether to save first.
        self._baseline: dict[str, Any] | None = None

        from .window_state import remember_window

        remember_window(
            self.widget,
            "settings",
            headers={"sources": self.sources_table.horizontalHeader()},
        )
        self._install_close_guard()
        asyncio.get_event_loop().create_task(self.reload())

    def show(self) -> None:
        self.widget.show()

    def raise_(self) -> None:
        self.widget.raise_()
        self.widget.activateWindow()

    # ---- unsaved changes ---------------------------------------------------

    def _install_close_guard(self) -> None:
        """Ask before a close (Close button or title bar) drops unsaved edits."""
        from PyQt6.QtCore import QEvent, QObject

        window = self

        class _CloseGuard(QObject):
            def eventFilter(self, obj, event):  # noqa: N802 - Qt API
                if event.type() == QEvent.Type.Close and not window._confirm_close():
                    event.ignore()
                    return True
                return False

        # Installed after remember_window's filter, so it runs first and a
        # cancelled close does not save the window geometry either.
        self.widget.installEventFilter(_CloseGuard(self.widget))

    def _confirm_close(self) -> bool:
        """Offer to save unsaved changes; False keeps the window open."""
        from PyQt6.QtWidgets import QMessageBox

        if self._loading or not has_unsaved_changes(self._baseline, self.build_config_dict()):
            return True

        box = QMessageBox(self.widget)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(_("Unsaved Changes"))
        can_save = self.btn_save.isEnabled()
        if can_save:
            box.setText(
                _("The settings have been changed but not saved. "
                  "Do you want to save them before closing?")
            )
            save_btn = box.addButton(_("Save"), QMessageBox.ButtonRole.AcceptRole)
        else:
            # Saving is blocked because the configuration could not be loaded.
            box.setText(
                _("The settings have been changed but cannot be saved because "
                  "the configuration could not be loaded. Discard the changes?")
            )
            save_btn = None
        discard_btn = box.addButton(_("Discard"), QMessageBox.ButtonRole.DestructiveRole)
        cancel_btn = box.addButton(_("Cancel"), QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(save_btn or cancel_btn)
        box.setEscapeButton(cancel_btn)
        box.exec()

        clicked = box.clickedButton()
        if save_btn is not None and clicked is save_btn:
            # _on_save reports a failure itself; stay open so nothing is lost.
            return self._on_save()
        if clicked is discard_btn:
            # The tray reuses this window: show the saved values next time.
            self._populate(self._loaded_config)
            return True
        return False

    def _on_dest_type_changed(self, dest_type: str) -> None:
        if not self._loading and dest_type != self._dest_paths.type:
            self.edit_dest_path.setText(
                self._dest_paths.switch(dest_type, self.edit_dest_path.text().strip())
            )
        is_ssh = dest_type == "ssh"
        self.edit_dest_host.setEnabled(is_ssh)
        self.spin_dest_port.setEnabled(is_ssh)
        self.edit_dest_user.setEnabled(is_ssh)
        self.edit_dest_key.setEnabled(is_ssh)
        self.btn_browse_key.setEnabled(is_ssh)
        self.combo_compression.setEnabled(is_ssh)
        self.lbl_compression.setEnabled(is_ssh)
        # Local validation rules change with the destination type.
        self._validate_dest_path()
        self._validate_key_path()

    # ---- on-the-fly path validation --------------------------------------

    def _mark_path_field(self, edit: Any, problem: str | None) -> None:
        if problem:
            edit.setStyleSheet(PATH_INVALID_STYLE)
            edit.setToolTip(problem)
        else:
            edit.setStyleSheet("")
            edit.setToolTip("")

    def _validate_field(self, edit: Any, kind: str, must_exist: bool = True) -> None:
        self._mark_path_field(edit, path_problem(edit.text(), kind, must_exist))

    def _validate_dest_path(self) -> None:
        if self.combo_dest_type.currentText() != "local":
            # Remote path: validated by the connection check, not locally.
            self._mark_path_field(self.edit_dest_path, None)
            return
        self._validate_field(self.edit_dest_path, "dir", must_exist=True)

    def _validate_key_path(self) -> None:
        if self.combo_dest_type.currentText() != "ssh":
            self._mark_path_field(self.edit_dest_key, None)
            return
        self._validate_field(self.edit_dest_key, "file", must_exist=True)

    # ---- source warning checks -------------------------------------------

    def _fill_source_warnings(self, row: int) -> None:
        from PyQt6.QtCore import Qt
        from PyQt6.QtWidgets import QTableWidgetItem

        path_item = self.sources_table.item(row, 1)
        text = path_item.text().strip() if path_item else ""
        if text:
            try:
                warnings = check_subvolume_warnings(Path(text))
            except Exception as exc:  # noqa: BLE001 - a check must never crash the GUI
                warnings = [_("Could not run checks: {error}").format(error=exc)]
        else:
            warnings = [_("Subvolume path is empty.")]

        item = QTableWidgetItem()
        item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
        if warnings:
            # The warning text goes straight into the cell so it is visible
            # without hovering; the tooltip repeats it for long lines.
            text = "; ".join(localized(warning) for warning in warnings)
            item.setText(f"⚠ {text}")
            item.setToolTip("\n".join(f"• {localized(warning)}" for warning in warnings))
        else:
            item.setText(_("OK"))
            item.setToolTip(_("No warnings for this subvolume."))
        self.sources_table.setItem(row, 3, item)

        # A missing subvolume path is also marked red in the path column.
        if path_item is not None:
            problem = path_problem(text, "dir", must_exist=True)
            if problem:
                from PyQt6.QtGui import QColor

                path_item.setToolTip(problem)
                path_item.setForeground(QColor("#da4453"))
            else:
                path_item.setToolTip("")
                path_item.setData(Qt.ItemDataRole.ForegroundRole, None)

    def _recheck_source_warnings(self) -> None:
        for row in range(self.sources_table.rowCount()):
            self._fill_source_warnings(row)
        # Give the (possibly long) warning texts room to be read.
        self.sources_table.resizeRowsToContents()

    def _on_browse_dest_path(self) -> None:
        from PyQt6.QtWidgets import QFileDialog

        if self.combo_dest_type.currentText() == "local":
            dir_path = QFileDialog.getExistingDirectory(
                self.widget, _("Select Destination Directory")
            )
            if dir_path:
                self.edit_dest_path.setText(dir_path)

    def _on_browse_key_path(self) -> None:
        from PyQt6.QtWidgets import QFileDialog

        file_path, _filter = QFileDialog.getOpenFileName(self.widget, _("Select SSH Key File"))
        if file_path:
            self.edit_dest_key.setText(file_path)

    def _on_browse_snapshot_base(self) -> None:
        from PyQt6.QtWidgets import QFileDialog

        dir_path = QFileDialog.getExistingDirectory(
            self.widget, _("Select Snapshot Base Directory")
        )
        if dir_path:
            self.edit_snapshot_base.setText(dir_path)

    def _on_browse_state_path(self) -> None:
        from PyQt6.QtWidgets import QFileDialog

        file_path, _filter = QFileDialog.getSaveFileName(
            self.widget, _("Select State Database File")
        )
        if file_path:
            self.edit_state_path.setText(file_path)

    def _on_browse_lock_path(self) -> None:
        from PyQt6.QtWidgets import QFileDialog

        file_path, _filter = QFileDialog.getSaveFileName(self.widget, _("Select Lock File"))
        if file_path:
            self.edit_lock_path.setText(file_path)

    def _on_select_network(self) -> None:
        asyncio.get_event_loop().create_task(self._select_network_async())

    async def _select_network_async(self) -> None:
        from PyQt6.QtCore import Qt
        from PyQt6.QtWidgets import QApplication, QInputDialog

        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            ssids = await asyncio.to_thread(list_wifi_ssids)
        finally:
            QApplication.restoreOverrideCursor()

        items = ["any", "offline"]
        for ssid in ssids:
            if ssid not in items:
                items.append(ssid)

        item, ok = QInputDialog.getItem(
            self.widget,
            _("Select Required Network"),
            _("Choose 'any', 'offline', or a specific Wi-Fi SSID:"),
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
            self.widget, _("Select Btrfs Subvolume Directory for Source")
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
                _("Invalid Subvolume"),
                _("The selected path '{path}' is not on a Btrfs filesystem.").format(
                    path=dir_path
                ),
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
                _("Invalid Subvolume Root"),
                _("The selected path '{path}' is not the root of a Btrfs subvolume.").format(
                    path=dir_path
                ),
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
        self._fill_source_warnings(row)

    def _on_remove_source(self) -> None:
        row = self.sources_table.currentRow()
        if row >= 0:
            self.sources_table.removeRow(row)

    async def reload(self) -> None:
        from .config_source import ConfigUnavailable, load_current_config

        error = ""
        try:
            config: Config | None = await load_current_config(self.client, self.config_path)
        except FileNotFoundError:
            # Nothing to overwrite: start from defaults and allow saving.
            config = None
            error = _(
                "{path} does not exist yet. The values below are "
                "defaults; saving creates the file."
            ).format(path=self.config_path)
        except ConfigUnavailable as exc:
            log.error("could not load %s: %s", self.config_path, exc)
            self._show_load_error(localized(exc), blocking=True)
            return
        except Exception as exc:  # noqa: BLE001 - invalid TOML or schema
            log.error("invalid configuration in %s: %s", self.config_path, exc)
            self._show_load_error(
                _(
                    "{path} is not a valid configuration:\n{error}\n\n"
                    "Saving will replace it with the values shown below."
                ).format(path=self.config_path, error=localized(exc)),
                blocking=False,
            )
            config = None
        else:
            self.lbl_load_error.setVisible(False)
            self.btn_save.setEnabled(True)
        if error:
            self._show_load_error(error, blocking=False)
        self._populate(config)

    def _show_load_error(self, message: str, *, blocking: bool) -> None:
        if blocking:
            message += "\n\n" + _(
                "Saving is disabled so the real configuration is not "
                "overwritten with default values. Start the backup service "
                "and press Reload."
            )
        self.lbl_load_error.setText(message)
        self.lbl_load_error.setVisible(True)
        self.btn_save.setEnabled(not blocking)

    def _on_reload(self) -> None:
        asyncio.get_event_loop().create_task(self.reload())

    def _populate(self, loaded: Config | None) -> None:
        from PyQt6.QtWidgets import QCheckBox, QTableWidgetItem

        self._loading = True
        self._loaded_config = loaded
        config = loaded or Config()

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
            self._fill_source_warnings(row)
        self.sources_table.resizeRowsToContents()

        # Populate Destination
        dest = config.destination
        self._dest_paths = (
            DestinationPaths.from_destination(dest)
            if loaded is not None
            else DestinationPaths(dest.type)
        )
        self.combo_dest_type.setCurrentText(dest.type)
        self.edit_dest_path.setText(str(dest.path) if loaded is not None else "")
        self.edit_dest_host.setText(dest.host or "")
        self.spin_dest_port.setValue(dest.port)
        self.edit_dest_user.setText(dest.user or "")
        self.edit_dest_key.setText(str(dest.key) if dest.key else "")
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
        self.combo_language.setCurrentIndex(LANGUAGE_CHOICES.index(config.language))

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

        # Re-run path validation (setText only emits textChanged when the
        # value actually changed).
        self._validate_dest_path()
        self._validate_key_path()
        self._validate_field(self.edit_snapshot_base, "dir", must_exist=True)
        self._validate_field(self.edit_state_path, "file", must_exist=False)
        self._validate_field(self.edit_lock_path, "file", must_exist=False)
        self._baseline = self.build_config_dict()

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
        dest = {
            "type": dest_type,
            **self._dest_paths.as_dict(self.edit_dest_path.text().strip()),
            "host": self.edit_dest_host.text().strip() if dest_type == "ssh" else None,
            "port": self.spin_dest_port.value() if dest_type == "ssh" else 22,
            "user": user_val if dest_type == "ssh" and user_val else None,
            "key": key_val if dest_type == "ssh" and key_val else None,
            "known_hosts": "/var/lib/btrfs-remote-backup/ssh/known_hosts"
            if dest_type == "ssh"
            else None,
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
            "version": 2,
            "language": LANGUAGE_CHOICES[self.combo_language.currentIndex()],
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

        from ..core.remote import make_destination
        from ..core.runner import Runner
        from ..core.setup import parse_config_dict

        config_dict = self.build_config_dict()
        try:
            cfg = parse_config_dict(config_dict)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(
                self.widget,
                _("Connection Check Failed"),
                _("Invalid configuration:\n{error}").format(error=localized(exc)),
            )
            return

        # The command is shown in both dialogs so the user can always verify
        # the connection externally.
        command = make_destination(cfg.destination, Runner()).test_command_line()
        try:
            warnings, _command = test_destination_connection(cfg.destination)
            message = _("Destination is reachable and remote setup is verified!")
            if warnings:
                message += "\n\n" + _("Warnings:") + "\n" + "\n".join(
                    f"• {localized(warning)}" for warning in warnings
                )
            message += "\n\n" + _("Equivalent shell command:") + f"\n{command}"
            QMessageBox.information(
                self.widget, _("Connection Successful"), message
            )
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(
                self.widget,
                _("Connection Check Failed"),
                f"{localized(exc)}\n\n" + _("Equivalent shell command:") + f"\n{command}",
            )

    def _on_save(self) -> bool:
        from PyQt6.QtWidgets import QMessageBox

        previous_language = self._loaded_config.language if self._loaded_config else None
        try:
            self._save_settings()
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(
                self.widget,
                _("Invalid Configuration"),
                _("Cannot save configuration:\n{error}").format(error=localized(exc)),
            )
            return False
        language = self._loaded_config.language if self._loaded_config else "auto"
        if language != previous_language:
            self._apply_language(language)
        message = _("Configuration successfully saved to {path}.").format(path=self.config_path)
        if language != previous_language:
            message += "\n\n" + _(
                "The new language is used from now on; open windows show it "
                "after they are opened again."
            )
        QMessageBox.information(self.widget, _("Settings Saved"), message)
        return True

    def _apply_language(self, language: str) -> None:
        """Switch this process (and, through the callback, the tray) to ``language``."""
        from ..i18n import setup_i18n

        setup_i18n(language)
        if self.on_language_changed is not None:
            try:
                self.on_language_changed(language)
            except Exception:  # noqa: BLE001 - the setting is saved either way
                log.exception("could not switch the tray to the new language")

    def _save_settings(self) -> None:
        from ..core.setup import changed_settings, render_config_toml
        from .auth_helper import write_file_privileged

        if not self.btn_save.isEnabled():
            raise RuntimeError(_("the current configuration could not be loaded"))
        config_dict = self.build_config_dict()
        toml_str = render_config_toml(config_dict)
        # Compare what will be on disk, not the form's own dict shape.
        new_config = parse_config(tomllib.loads(toml_str))
        changed = changed_settings(self._loaded_config, new_config)
        with audited("save-settings", path=self.config_path, changed=changed or ["(none)"]):
            write_file_privileged(str(self.config_path), toml_str)
        self._loaded_config = new_config
        self._baseline = config_dict

        if self.client and self.client.connected:
            mode = config_dict["schedule"]["mode"]
            custom = config_dict["schedule"].get("custom") or ""
            asyncio.get_event_loop().create_task(
                self.client.set_schedule(mode, custom)
            )
            asyncio.get_event_loop().create_task(
                self.client.set_retention(
                    config_dict["retention"]["keep_all_hours"],
                    config_dict["retention"]["keep_hourly"],
                    config_dict["retention"]["keep_daily"],
                    config_dict["retention"]["keep_weekly"],
                    config_dict["retention"]["keep_monthly"],
                    config_dict["retention"]["keep_yearly"],
                    config_dict["local_retention"]["keep_snapshots"],
                )
            )

    def _on_remote_setup(self) -> None:
        asyncio.get_event_loop().create_task(self._run_remote_setup())

    async def _run_remote_setup(self) -> None:
        """Run the guided remote setup and adopt the values that worked."""
        from .remote_setup import run_guarded_remote_setup

        await run_guarded_remote_setup(self.client, self.widget, self._remote_setup_dialog)

    def _remote_setup_dialog(self) -> bool:
        """Show the wizard and save its values; True when both succeeded."""
        from PyQt6.QtWidgets import QMessageBox

        from .remote_setup import RemoteSetupWizard

        current = {
            "host": self.edit_dest_host.text().strip(),
            "port": self.spin_dest_port.value(),
            "user": self.edit_dest_user.text().strip(),
            # The remote setup is for SSH: offer the SSH path even while the
            # local type (and its path) is selected.
            "path": (
                self.edit_dest_path.text().strip()
                if self.combo_dest_type.currentText() == "ssh"
                else self._dest_paths.paths.get("ssh", "")
            ),
            "key": self.edit_dest_key.text().strip(),
        }
        retention = {
            "keep_all_hours": self.spin_keep_all_hours.value(),
            "keep_hourly": self.spin_keep_hourly.value(),
            "keep_daily": self.spin_keep_daily.value(),
            "keep_weekly": self.spin_keep_weekly.value(),
            "keep_monthly": self.spin_keep_monthly.value(),
            "keep_yearly": self.spin_keep_yearly.value(),
        }
        wizard = RemoteSetupWizard(
            current=current, retention=retention, parent=self.widget
        )
        if not wizard.exec() or not wizard.result:
            return False

        self._apply_remote_setup_values(wizard.result)
        detail = "\n".join(f"• {localized(line)}" for line in wizard.messages)
        if wizard.warnings:
            detail += "\n" + "\n".join(
                "• " + _("Warning: {message}").format(message=localized(line))
                for line in wizard.warnings
            )
        try:
            self._save_settings()
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(
                self.widget,
                _("Remote Setup Finished"),
                _(
                    "The remote setup succeeded and the values below were filled "
                    "in, but saving the configuration failed:\n{error}\n\n{detail}"
                ).format(error=localized(exc), detail=detail),
            )
            return False
        QMessageBox.information(
            self.widget,
            _("Remote Setup Complete"),
            _(
                "The remote setup succeeded and the configuration was updated "
                "with the values that worked:\n\n{detail}\n\n"
                "The backup service will now be restarted to use it."
            ).format(detail=detail),
        )
        return True

    def _apply_remote_setup_values(self, values: dict[str, Any]) -> None:
        """Copy working setup values into the Destination tab fields."""
        self.combo_dest_type.setCurrentText("ssh")
        self.edit_dest_host.setText(str(values.get("host") or ""))
        self.spin_dest_port.setValue(int(values.get("port") or 22))
        self.edit_dest_user.setText(str(values.get("user") or ""))
        self.edit_dest_path.setText(str(values.get("path") or ""))
        self.edit_dest_key.setText(str(values.get("key") or ""))
