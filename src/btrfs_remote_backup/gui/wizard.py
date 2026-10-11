"""Qt setup wizard for btrfs-remote-backup (M4 Onboarding).

Provides a step-by-step assistant for first-time setup:
1. Welcome & introduction
2. Source subvolume auto-detection & selection
3. Destination selection (SSH / Local)
4. SSH key provisioning & administrator receiver installation
5. Schedule & retention preset selection
6. Summary & initial backup launch option
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from ..config import DEFAULT_SSH_KEY
from ..core.remote_provision import run_remote_setup
from ..core.setup import (
    generate_ssh_key,
    guess_admin_user,
    guess_private_key,
    save_config_toml,
    test_destination_connection,
)
from ..core.setup_memory import load_last_setup, save_last_setup
from ..i18n import _, localized
from ..journal import audited
from .wizard_presenter import WizardPresenter

log = logging.getLogger(__name__)


class WizardWindow:  # pragma: no cover - requires display
    """Qt Setup Wizard window."""

    def __init__(
        self,
        client: Any = None,
        presenter: WizardPresenter | None = None,
        config_path: Path | None = None,
    ) -> None:
        from PyQt6.QtWidgets import (
            QButtonGroup,
            QCheckBox,
            QFormLayout,
            QGroupBox,
            QHBoxLayout,
            QLabel,
            QLineEdit,
            QPushButton,
            QRadioButton,
            QStackedWidget,
            QVBoxLayout,
            QWidget,
        )

        self.client = client
        self.config_path = config_path
        self.presenter = presenter or WizardPresenter()

        self.widget = QWidget()
        self.widget.setWindowTitle(_("btrfs-remote-backup — Setup Wizard"))
        self.widget.resize(600, 480)
        from .window_state import remember_window

        remember_window(self.widget, "setup-wizard")

        self.stack = QStackedWidget()

        # Step 0: Welcome
        self.page_welcome = QWidget()
        w_layout = QVBoxLayout(self.page_welcome)
        title = QLabel(_("<h2>Welcome to Btrfs Remote Backup</h2>"))
        desc = QLabel(
            _("This wizard will guide you through setting up Time-Machine-like automated "
            "incremental backups of your Btrfs subvolumes.<br><br>"
            "<b>Requirements:</b><br>"
            "• At least one Btrfs subvolume to back up (e.g., / or /home)<br>"
            "• A remote host running Btrfs over SSH or a locally attached Btrfs disk.<br><br>"
            "Click <b>Next</b> to begin auto-detecting your subvolumes.")
        )
        desc.setWordWrap(True)
        w_layout.addWidget(title)
        w_layout.addWidget(desc)
        w_layout.addStretch()

        # Step 1: Choose What
        self.page_what = QWidget()
        what_layout = QVBoxLayout(self.page_what)
        what_layout.addWidget(QLabel(_("<h3>Step 1: Choose Subvolumes to Back Up</h3>")))
        self.sources_group = QGroupBox(_("Detected Btrfs Subvolumes"))
        self.sources_layout = QVBoxLayout(self.sources_group)
        self.warnings_label = QLabel()
        self.warnings_label.setStyleSheet("color: #b58900; font-weight: bold;")
        self.warnings_label.setWordWrap(True)
        what_layout.addWidget(self.sources_group)
        what_layout.addWidget(self.warnings_label)
        what_layout.addStretch()

        # Step 2: Choose Where
        self.page_where = QWidget()
        where_layout = QVBoxLayout(self.page_where)
        where_layout.addWidget(QLabel(_("<h3>Step 2: Choose Backup Destination</h3>")))

        self.dest_type_group = QGroupBox(_("Destination Type"))
        dest_type_layout = QHBoxLayout(self.dest_type_group)
        self.rb_ssh = QRadioButton(_("Remote host over SSH"))
        self.rb_local = QRadioButton(_("Locally attached Btrfs disk"))
        self.rb_ssh.setChecked(True)
        dest_type_layout.addWidget(self.rb_ssh)
        dest_type_layout.addWidget(self.rb_local)

        self.dest_form_group = QGroupBox(_("Destination Details"))
        dest_form = QFormLayout(self.dest_form_group)
        self.edit_host = QLineEdit()
        self.edit_port = QLineEdit("22")
        self.edit_user = QLineEdit("btrfs-backup")
        self.edit_path = QLineEdit("/mnt/backup-disk/btrfs-remote-backup")
        dest_form.addRow(_("Remote Host:"), self.edit_host)
        dest_form.addRow(_("SSH Port:"), self.edit_port)
        dest_form.addRow(_("SSH User:"), self.edit_user)
        dest_form.addRow(_("Destination Path:"), self.edit_path)

        self.btn_test = QPushButton(_("Test Connection"))
        self.btn_test.clicked.connect(self._on_test_connection)

        self.rb_ssh.toggled.connect(self._on_dest_type_changed)

        where_layout.addWidget(self.dest_type_group)
        where_layout.addWidget(self.dest_form_group)
        where_layout.addWidget(self.btn_test)
        where_layout.addStretch()

        # Step 3: Set Up Access
        self.page_access = QWidget()
        access_layout = QVBoxLayout(self.page_access)
        access_layout.addWidget(QLabel(_("<h3>Step 3: Set Up Remote Access</h3>")))

        self.edit_key_path = QLineEdit(str(DEFAULT_SSH_KEY))
        self.btn_browse_key_path = QPushButton(_("Browse…"))
        self.btn_browse_key_path.clicked.connect(
            lambda: self._browse_key_file(self.edit_key_path)
        )
        key_path_box = QHBoxLayout()
        key_path_box.addWidget(self.edit_key_path)
        key_path_box.addWidget(self.btn_browse_key_path)

        self.edit_admin_user = QLineEdit()
        self.edit_admin_user.setPlaceholderText(guess_admin_user())
        self.edit_admin_key = QLineEdit(str(guess_private_key()))
        self.btn_browse_admin_key = QPushButton(_("Browse…"))
        self.btn_browse_admin_key.clicked.connect(
            lambda: self._browse_key_file(self.edit_admin_key)
        )
        admin_key_box = QHBoxLayout()
        admin_key_box.addWidget(self.edit_admin_key)
        admin_key_box.addWidget(self.btn_browse_admin_key)

        access_form = QFormLayout()
        access_form.addRow(_("User name:"), self.edit_admin_user)
        access_form.addRow(_("Key file:"), admin_key_box)
        access_form.addRow(_("Runtime SSH key location:"), key_path_box)

        btn_gen_key = QPushButton(_("Generate SSH Key"))
        btn_gen_key.clicked.connect(self._on_generate_key)

        instructions = QLabel(
            _("<b>Remote access:</b><br>"
            "The wizard uses the administrator connection once to install one "
            "canonical forced receiver, create the dedicated btrfs-backup account, "
            "validate sudoers, and configure the destination. It never asks you to "
            "edit authorized_keys or choose a receiver mode.")
        )
        instructions.setWordWrap(True)

        access_layout.addLayout(access_form)
        access_layout.addWidget(btn_gen_key)
        access_layout.addWidget(instructions)
        access_layout.addStretch()

        # Step 4: Schedule & Retention
        self.page_schedule = QWidget()
        sched_layout = QVBoxLayout(self.page_schedule)
        sched_layout.addWidget(QLabel(_("<h3>Step 4: Schedule & Retention Preset</h3>")))

        self.preset_bg = QButtonGroup(self.page_schedule)
        self.rb_conservative = QRadioButton(_("Conservative (Hourly, 5 yrs, 3 local)"))
        self.rb_balanced = QRadioButton(_("Balanced (Hourly, 3 yrs, 2 local)"))
        self.rb_space = QRadioButton(_("Space-saving (Daily, 1 yr, 1 local)"))
        self.rb_balanced.setChecked(True)

        self.preset_bg.addButton(self.rb_conservative, 1)
        self.preset_bg.addButton(self.rb_balanced, 2)
        self.preset_bg.addButton(self.rb_space, 3)

        sched_layout.addWidget(self.rb_conservative)
        sched_layout.addWidget(self.rb_balanced)
        sched_layout.addWidget(self.rb_space)
        sched_layout.addStretch()

        # Step 5: Summary & Finish
        self.page_summary = QWidget()
        summary_layout = QVBoxLayout(self.page_summary)
        summary_layout.addWidget(QLabel(_("<h3>Step 5: Review & Finish</h3>")))

        self.summary_group = QGroupBox(_("Configuration Summary"))
        self.summary_form = QFormLayout(self.summary_group)
        self.chk_first_backup = QCheckBox(_("Run initial full backup immediately"))
        self.chk_first_backup.setChecked(True)

        summary_layout.addWidget(self.summary_group)
        summary_layout.addWidget(self.chk_first_backup)
        summary_layout.addStretch()

        # Add pages to stacked widget
        self.stack.addWidget(self.page_welcome)
        self.stack.addWidget(self.page_what)
        self.stack.addWidget(self.page_where)
        self.stack.addWidget(self.page_access)
        self.stack.addWidget(self.page_schedule)
        self.stack.addWidget(self.page_summary)

        # Bottom navigation buttons
        nav_layout = QHBoxLayout()
        self.btn_back = QPushButton(_("Back"))
        self.btn_next = QPushButton(_("Next"))
        self.btn_cancel = QPushButton(_("Cancel"))

        self.btn_back.clicked.connect(self._on_prev)
        self.btn_next.clicked.connect(self._on_next)
        self.btn_cancel.clicked.connect(self.widget.close)

        nav_layout.addWidget(self.btn_back)
        nav_layout.addStretch()
        nav_layout.addWidget(self.btn_cancel)
        nav_layout.addWidget(self.btn_next)

        main_layout = QVBoxLayout(self.widget)
        main_layout.addWidget(self.stack)
        main_layout.addLayout(nav_layout)

        self._load_existing_destination()
        self._load_last_setup()
        self._refresh_page()

    def _load_existing_destination(self) -> None:
        """Prefill the wizard from an example or previously saved config."""

        path = self.config_path
        if path is None or not Path(path).is_file():
            return
        try:
            import tomllib

            with Path(path).open("rb") as handle:
                data = tomllib.load(handle)
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        destination = data.get("destination")
        if not isinstance(destination, dict):
            return
        if destination.get("type") == "local":
            self.rb_local.setChecked(True)
        else:
            self.rb_ssh.setChecked(True)
        if destination.get("host"):
            self.edit_host.setText(str(destination["host"]))
        if destination.get("port") not in (None, ""):
            self.edit_port.setText(str(destination["port"]))
        if destination.get("user"):
            self.edit_user.setText(str(destination["user"]))
        from ..config import destination_path_key

        path_key = destination_path_key(str(destination.get("type") or "ssh"))
        if destination.get(path_key):
            self.edit_path.setText(str(destination[path_key]))
        if destination.get("key"):
            self.edit_key_path.setText(str(destination["key"]))
            self.presenter.state.ssh_key_path = str(destination["key"])

    def _load_last_setup(self) -> None:
        """Prefill the values of the last remote setup (never a password).

        They win over the configuration file, so a retry after a failure
        starts from what was typed last.  A local destination keeps its own.
        """
        if self.rb_local.isChecked():
            return
        remembered = load_last_setup()
        edits = (
            ("host", self.edit_host),
            ("port", self.edit_port),
            ("user", self.edit_user),
            ("path", self.edit_path),
            ("key", self.edit_key_path),
            ("admin_key", self.edit_admin_key),
        )
        for name, edit in edits:
            if remembered.get(name):
                edit.setText(str(remembered[name]))
        if remembered.get("key"):
            self.presenter.state.ssh_key_path = str(remembered["key"])
        if remembered.get("admin_user"):
            # Step 3 shows the user part; Next recomposes it with the host.
            self.presenter.state.admin_target = str(remembered["admin_user"])

    def show(self) -> None:
        self.widget.show()

    def raise_(self) -> None:
        self.widget.raise_()
        self.widget.activateWindow()

    def _refresh_page(self) -> None:
        from PyQt6.QtWidgets import QCheckBox, QLabel

        step = self.presenter.current_step()
        self.stack.setCurrentIndex(step)

        self.btn_back.setEnabled(step > 0)
        self.btn_next.setText(
            _("Finish") if step == WizardPresenter.TOTAL_STEPS - 1 else _("Next")
        )
        # The last step offers Back but no Cancel: from the summary the only
        # meaningful actions are finishing or stepping back to correct values.
        self.btn_cancel.setVisible(step < WizardPresenter.TOTAL_STEPS - 1)

        if step == 1:  # What
            while self.sources_layout.count():
                child = self.sources_layout.takeAt(0)
                if child.widget():
                    child.widget().deleteLater()
            for src in self.presenter.state.detected_sources:
                chk = QCheckBox(f"{src['name']} ({src['subvolume']})")
                chk.setChecked(bool(src.get("enabled")))
                chk.toggled.connect(
                    lambda checked, s=src: s.update({"enabled": checked})
                )
                self.sources_layout.addWidget(chk)
            if self.presenter.state.warnings:
                self.warnings_label.setText(
                    "\n".join(localized(warning) for warning in self.presenter.state.warnings)
                )
            else:
                self.warnings_label.setText("")

        elif step == 2:  # Where
            self._sync_where_from_ui()

        elif step == 3:  # Access
            self.edit_admin_user.setText(
                self.presenter.state.admin_target.split("@", 1)[0]
            )
            self.edit_key_path.setText(self.presenter.state.ssh_key_path)

        elif step == 5:  # Summary
            while self.summary_form.rowCount():
                self.summary_form.removeRow(0)
            for label, val in self.presenter.summary_rows():
                self.summary_form.addRow(f"{label}:", QLabel(val))

    def _sync_where_from_ui(self) -> None:
        is_ssh = self.rb_ssh.isChecked()
        self.presenter.state.dest_type = "ssh" if is_ssh else "local"
        self.presenter.state.dest_host = self.edit_host.text().strip()
        try:
            self.presenter.state.dest_port = int(self.edit_port.text().strip() or "22")
        except ValueError:
            self.presenter.state.dest_port = 22
        self.presenter.state.dest_user = self.edit_user.text().strip()
        self.presenter.state.dest_path = self.edit_path.text().strip()

    def _on_dest_type_changed(self, is_ssh: bool) -> None:
        self.edit_host.setEnabled(is_ssh)
        self.edit_port.setEnabled(is_ssh)
        self.edit_user.setEnabled(is_ssh)

    def _browse_key_file(self, edit: Any) -> None:
        from PyQt6.QtWidgets import QFileDialog

        file_path, _filter = QFileDialog.getOpenFileName(self.widget, _("Select SSH Key File"))
        if file_path:
            edit.setText(file_path)

    def _on_generate_key(self) -> None:
        from PyQt6.QtWidgets import QMessageBox

        key_path = Path(self.edit_key_path.text().strip())
        try:
            _path, pub = generate_ssh_key(key_path)
            self.presenter.state.ssh_key_path = str(key_path)
            self.presenter.state.ssh_pub_key = pub
            QMessageBox.information(
                self.widget,
                _("Key Generated"),
                _("SSH key created at {path}").format(path=key_path),
            )
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self.widget, _("Key Generation Failed"), localized(exc))

    def _on_test_connection(self) -> None:
        from PyQt6.QtWidgets import QMessageBox

        self._sync_where_from_ui()
        ok, msg = self.presenter.can_advance()
        if not ok:
            QMessageBox.warning(self.widget, _("Validation Error"), msg)
            return

        config_dict = self.presenter.build_config_dict()
        try:
            from ..core.setup import parse_config_dict

            cfg = parse_config_dict(config_dict)
            warnings, command = test_destination_connection(cfg.destination)
            message = _("Destination is reachable and verified!")
            if warnings:
                message += "\n\n" + _("Warnings:") + "\n" + "\n".join(
                    f"• {localized(warning)}" for warning in warnings
                )
            message += "\n\n" + _("Equivalent shell command:") + f"\n{command}"
            QMessageBox.information(self.widget, _("Connection Successful"), message)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self.widget, _("Connection Failed"), localized(exc))

    def _on_prev(self) -> None:
        if self.presenter.prev_step():
            self._refresh_page()

    def _on_next(self) -> None:
        from PyQt6.QtWidgets import QMessageBox

        if self.presenter.current_step() == 2:
            self._sync_where_from_ui()
        elif self.presenter.current_step() == 3:
            admin_user = self.edit_admin_user.text().strip()
            host = self.presenter.state.dest_host
            self.presenter.state.admin_target = (
                f"{admin_user}@{host}" if admin_user and host else ""
            )
            self.presenter.state.ssh_key_path = self.edit_key_path.text().strip()

        if self.presenter.current_step() == 4:
            if self.rb_conservative.isChecked():
                self.presenter.state.selected_preset = "conservative"
            elif self.rb_space.isChecked():
                self.presenter.state.selected_preset = "space-saving"
            else:
                self.presenter.state.selected_preset = "balanced"

        if self.presenter.current_step() == 5:
            self.presenter.state.perform_first_backup = self.chk_first_backup.isChecked()
            self._finish_wizard()
            return

        ok, msg = self.presenter.can_advance()
        if not ok:
            QMessageBox.warning(self.widget, _("Cannot Proceed"), msg)
            return

        if self.presenter.next_step():
            self._refresh_page()

    async def _start_service(self, first_backup: bool) -> None:
        """Start the daemon for the new configuration, then the first backup."""
        from .auth_helper import restart_daemon_and_connect

        connected = await restart_daemon_and_connect(self.client)
        if first_backup and connected:
            try:
                await self.client.start_backup([], full=True)
            except Exception as exc:  # noqa: BLE001
                log.error("could not start the first backup: %s", exc)

    def _finish_wizard(self) -> None:
        from PyQt6.QtWidgets import QMessageBox

        from .auth_helper import write_file_privileged

        config_dict = self.presenter.build_config_dict()
        try:
            if self.presenter.state.dest_type == "ssh":
                key_path, _pub = generate_ssh_key(
                    Path(self.presenter.state.ssh_key_path)
                )
                self.presenter.state.ssh_key_path = str(key_path)
                config_dict["destination"]["key"] = str(key_path)  # type: ignore[index]
                from ..core.setup import parse_config_dict

                candidate = parse_config_dict(config_dict)
                admin_key_text = self.edit_admin_key.text().strip()
                admin_target = self.presenter.state.admin_target
                save_last_setup(
                    {
                        **config_dict["destination"],  # type: ignore[dict-item]
                        "admin_user": admin_target.rsplit("@", 1)[0] if admin_target else None,
                        "admin_key": admin_key_text if admin_target else None,
                    }
                )
                result = run_remote_setup(
                    admin=self.presenter.state.admin_target,
                    admin_key=Path(admin_key_text) if admin_key_text else None,
                    destination=candidate.destination,
                    public_key=Path(f"{key_path}.pub"),
                    retention=config_dict["retention"],  # type: ignore[arg-type]
                    write_file=write_file_privileged,
                    echo=log.info,
                )
                log.info("remote setup: %s", "; ".join(result.messages))
                for warning in result.warnings:
                    log.warning("remote setup: %s", warning)
                # The values that worked for the setup become the configuration.
                config_dict["destination"].update(  # type: ignore[union-attr]
                    {key: value for key, value in result.destination.items() if value is not None}
                )
            config_path = self.config_path or Path("/etc/btrfs-remote-backup/config.toml")
            destination = config_dict["destination"]
            with audited(
                "save-config",
                path=config_path,
                destination=destination.get("type"),  # type: ignore[union-attr]
                host=destination.get("host"),  # type: ignore[union-attr]
                destination_path=destination.get("path"),  # type: ignore[union-attr]
                sources=[source.get("name") for source in config_dict["sources"]],  # type: ignore[union-attr]
            ):
                save_config_toml(config_dict, config_path)
            QMessageBox.information(
                self.widget,
                _("Setup Complete"),
                _("Configuration saved to /etc/btrfs-remote-backup/config.toml."),
            )
            asyncio.get_event_loop().create_task(
                self._start_service(self.presenter.state.perform_first_backup)
            )
            self.widget.close()
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(
                self.widget, _("Failed to Save Configuration"), localized(exc)
            )
