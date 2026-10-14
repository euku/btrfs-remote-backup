"""Guided remote-setup wizard for the settings window.

Mirrors the flow of ``btrfs-remote-backup setup --type ssh --admin ...``: the
destination values, the administrator connection used once to install the
canonical receiver, and the runtime key.  Afterwards the values that worked
for the setup are handed back so the current configuration can be updated.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shlex
import shutil
import stat
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

from ..config import DEFAULT_SSH_KEY, DEFAULT_SSH_KNOWN_HOSTS, DEFAULT_SSH_USER, Config
from ..core.remote_provision import destination_values, run_remote_setup
from ..core.setup import (
    DEFAULT_DEST_PATH,
    PRESETS,
    generate_ssh_key,
    guess_admin_user,
    guess_private_key,
)
from ..core.setup_memory import load_last_setup, save_last_setup
from ..core.setup_validation import validate_access, validate_destination
from ..errors import BtrfsRemoteBackupError
from ..i18n import N_, Translatable, _, localized
from ..journal import audited

log = logging.getLogger(__name__)

T = TypeVar("T")


def shows_remote_setup_needed(output: str) -> bool:
    """True when a report shows the remote setup is missing or broken.

    Used to launch the Remote Setup Wizard automatically.  Triggered by any
    error that makes clear the connection and the remote setup are not in
    place: an invalid destination configuration (missing key material, a
    missing known-hosts parent), a failing destination connection, a missing
    configuration file, or an unreadable ``config.toml``.
    """
    text = output or ""
    if not text:
        return False
    markers = (
        "destination configuration is invalid",
        "SSH Key Path does not exist",
        "SSH known-hosts parent does not exist",
        "configuration file not found",
    )
    # The configuration error may be shown in the interface language.
    translated = _(
        "configuration file not found: {path}\n"
        "Copy the example from data/config/config.example.toml to get started."
    ).split("{")[0]
    if any(marker in text for marker in (*markers, translated)):
        return True
    # ``check`` output may be in English or in the interface language.
    failed_lines = {"destination {destination}: FAILED", _("destination {destination}: FAILED")}
    for line in text.splitlines():
        stripped = line.strip()
        for template in failed_lines:
            prefix, _sep, suffix = template.partition("{destination}")
            if stripped.startswith(prefix) and stripped.endswith(suffix):
                return True
    return "Permission denied" in text and "config.toml" in text


#: Automatic backups stay paused at most this long while the wizard is open,
#: so a crashed GUI cannot leave them paused forever.
SETUP_PAUSE_MINUTES = 120

BACKUP_RUNNING_MESSAGE = N_(
    "A backup is running right now. The remote setup changes the destination "
    "the backup is writing to, so the run must complete first.\n\n"
    "Open the remote setup again when the backup has finished."
)


async def hold_backups_for_setup(client: Any) -> tuple[bool, bool]:
    """Keep the daemon from backing up while the remote setup wizard is open.

    Returns ``(busy, paused)``: *busy* when a backup is running, in which case
    the wizard must not open; *paused* when this call paused the automatic
    backups and :func:`release_backups_after_setup` must resume them.
    A daemon that cannot be reached runs no backup, so the wizard may open.
    """
    if client is None:
        return False, False
    try:
        if not client.connected:
            await client.connect()
        status = await client.get_status()
    except Exception as exc:  # noqa: BLE001 - unreachable daemon: nothing runs
        log.info("backup service not reachable before the remote setup: %s", exc)
        return False, False
    if status.get("state") == "running":
        return True, False
    if status.get("state") == "paused" or status.get("paused_until"):
        return False, False  # the user paused them; leave that alone
    try:
        await client.pause(SETUP_PAUSE_MINUTES)
    except Exception as exc:  # noqa: BLE001 - e.g. authorization refused
        log.warning("could not pause automatic backups for the remote setup: %s", exc)
        return False, False
    return False, True


async def load_config_for_setup(client: Any) -> tuple[Config | None, str]:
    """Read the current configuration before the remote setup replaces part of it.

    Like :func:`.config_source.load_config_for_update`, but a stopped daemon
    is started first: the root-owned file is then only readable through it,
    and without it the setup would offer to replace the whole configuration.
    The setup restarts the daemon afterwards anyway, and saving needs the same
    (cached) administrator authorization.
    """
    from .auth_helper import restart_daemon_and_connect
    from .config_source import load_config_for_update

    base, problem = await load_config_for_update(client)
    if not problem or client is None or client.connected:
        return base, problem
    log.info("backup service not reachable; starting it to read the configuration")
    if not await restart_daemon_and_connect(client):
        return base, problem
    return await load_config_for_update(client)


async def release_backups_after_setup(client: Any, paused: bool) -> None:
    """Resume the automatic backups paused by :func:`hold_backups_for_setup`."""
    if not paused:
        return
    try:
        await client.resume()
    except Exception as exc:  # noqa: BLE001
        log.warning("could not resume automatic backups after the remote setup: %s", exc)


async def run_modal(show: Callable[[], T]) -> T:
    """Run a blocking Qt dialog from a plain loop callback and await its result.

    ``exec()`` spins a nested Qt loop; doing that inside a running asyncio
    task would let other tasks be entered re-entrantly under qasync.
    """
    loop = asyncio.get_running_loop()
    future: asyncio.Future[T] = loop.create_future()

    def call() -> None:
        try:
            future.set_result(show())
        except BaseException as exc:  # noqa: BLE001 - handed to the awaiter
            future.set_exception(exc)

    loop.call_soon(call)
    return await future


async def run_guarded_remote_setup(
    client: Any, parent: Any, run_wizard: Callable[[], bool]
) -> bool:
    """Run the remote setup wizard with the backup daemon held off.

    Refuses while a backup is running, pauses the automatic backups while the
    wizard is open and resumes them when it closes.  ``run_wizard`` shows the
    wizard and saves its result, returning True on success; the daemon is
    then restarted so it uses the new configuration.
    """
    busy, paused = await hold_backups_for_setup(client)
    if busy:
        from PyQt6.QtWidgets import QMessageBox

        await run_modal(
            lambda: QMessageBox.warning(parent, _("Backup Running"), _(BACKUP_RUNNING_MESSAGE))
        )
        return False
    try:
        succeeded = await run_modal(run_wizard)
        if succeeded:
            from .auth_helper import restart_daemon_and_connect

            # Restart while still paused, so no scheduled run can start in
            # between and be cut off by the restart.
            await restart_daemon_and_connect(client)
    finally:
        # A restarted daemon starts unpaused; resuming it again is harmless.
        await release_backups_after_setup(client, paused)
    return succeeded


def save_setup_result(
    destination: dict[str, Any],
    retention: dict[str, int],
    config_path: Path | None = None,
    *,
    base: Config | None = None,
) -> None:
    """Persist working setup values into the configuration file.

    ``base`` is the current configuration, read by the caller (it is
    root-owned, see :mod:`.config_source`).  Only the destination and the
    retention are replaced.  Without a ``base`` a fresh configuration is
    written from the detected subvolumes, so the guided setup can complete
    from an unusable state -- callers must ask before doing that to a file
    that exists.  The write goes through the privileged helper.
    """
    from ..config import DEFAULT_CONFIG_PATH
    from ..core.setup import config_to_dict, detect_subvolumes, render_config_toml
    from .auth_helper import write_file_privileged

    config_path = Path(config_path or DEFAULT_CONFIG_PATH)
    if base is not None:
        data = config_to_dict(base)
    else:
        detected, _warnings = detect_subvolumes()
        sources = [
            {
                "subvolume": str(entry["subvolume"]),
                "name": str(entry["name"]),
                "enabled": bool(entry.get("enabled")),
            }
            for entry in detected
        ] or [{"subvolume": "/", "name": "root", "enabled": True}]
        data = {
            "version": 2,
            "language": "auto",
            "schedule": {
                "mode": "hourly",
                "on_ac_only": True,
                "require_network": "any",
                "skip_if_metered": True,
            },
            "sources": sources,
            "destination": {},
            "retention": dict(PRESETS["balanced"]["retention"]),
            "local_retention": dict(PRESETS["balanced"]["local_retention"]),
            "behaviour": {"allow_full_send": "ask", "notify": "errors"},
        }
    previous = dict(data.get("destination") or {})
    merged = dict(previous)
    # Remote setup always produces an SSH destination.  A local path that was
    # active so far is kept as the inactive (local_path) one.
    if previous.get("type", "ssh") != "ssh":
        merged["other_path"] = previous.get("path")
        merged["path"] = None
    merged.update({key: value for key, value in destination.items() if value is not None})
    merged["type"] = "ssh"
    data["destination"] = merged
    if retention:
        data["retention"] = dict(retention)
    write_file_privileged(str(config_path), render_config_toml(data))


def _is_error_line(line: str) -> bool:
    """True for lines that carry the cause of a failure (shown in red)."""
    text = line.strip()
    lowered = text.lower()
    return (
        text.startswith(("ROOT CAUSE:", _("ROOT CAUSE: {cause}").split("{")[0]))
        or "permission denied" in lowered
        or lowered.startswith(("error", "ssh:", "destination check"))
        or "failed" in lowered
        or "not reachable" in lowered
    )


def generate_runtime_key(key_path: Path) -> Path:
    """Create the runtime SSH key, elevating once via pkexec when needed.

    ``generate_ssh_key`` works for root (the CLI flow).  A user-session GUI
    cannot write ``/var/lib`` directly, so the same Ed25519 key is created
    through a one-shot polkit authorization in that case.  An existing key
    pair (possibly root-owned from an earlier elevated run) is reused as-is;
    regenerating would only prompt for overwrite and fail.  Returns the final
    key path either way.
    """
    key_path = key_path.expanduser()
    pub_path = Path(f"{key_path}.pub")
    try:
        path, _public = generate_ssh_key(key_path)
        return path
    except (BtrfsRemoteBackupError, OSError) as exc:
        error = exc
    if not key_path.exists():
        log.info("direct key generation failed (%s); retrying with pkexec", error)
        with audited("generate-ssh-key", path=key_path, elevated=True):
            _generate_key_elevated(key_path)
        _secure_key_permissions(key_path, elevate=True)
        return key_path
    if not pub_path.is_file():
        raise BtrfsRemoteBackupError(
            Translatable("public key missing at {path}", path=pub_path)
        ) from error
    # The pair exists -- the failure was about permissions (root-owned files
    # from an earlier elevated run).  Secure them through the helper instead.
    _secure_key_permissions(key_path, elevate=True)
    return key_path


def _generate_key_elevated(key_path: Path) -> None:
    """Run ssh-keygen through pkexec, creating the parent directory first.

    Every subprocess failure carries the tool's own diagnostics -- a bare
    exit status is never enough to understand what went wrong.
    """
    pkexec = shutil.which("pkexec")
    ssh_keygen = shutil.which("ssh-keygen")
    if not pkexec or not ssh_keygen:
        raise BtrfsRemoteBackupError(
            Translatable(
                "cannot create {path}: administrator privileges are required "
                "(install polkit/pkexec or run the setup wizard as root)",
                path=key_path,
            )
        )
    commands: list[list[str]] = []
    install = shutil.which("install")
    if not key_path.parent.is_dir() and install:
        commands.append([pkexec, install, "-d", "-m", "755", str(key_path.parent)])
    commands.append(
        [
            pkexec,
            ssh_keygen,
            "-t",
            "ed25519",
            "-N",
            "",
            "-f",
            str(key_path),
            "-C",
            "btrfs-remote-backup",
        ]
    )
    for cmd in commands:
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or "").strip()
            raise BtrfsRemoteBackupError(
                Translatable(
                    "remote setup command failed (exit {code}): {command}\n{detail}",
                    code=res.returncode,
                    command=shlex.join(cmd),
                    detail=detail,
                )
            )
    pub_path = Path(f"{key_path}.pub")
    if not pub_path.is_file():
        raise BtrfsRemoteBackupError(Translatable("public key missing at {path}", path=pub_path))


def _secure_key_permissions(key_path: Path, *, elevate: bool) -> None:
    """Bring the key pair to 0600/0644, elevating only when necessary."""
    pub_path = Path(f"{key_path}.pub")
    for path, mode in ((key_path, 0o600), (pub_path, 0o644)):
        try:
            if stat.S_IMODE(path.stat().st_mode) != mode:
                path.chmod(mode)
        except OSError as exc:
            if not elevate:
                raise BtrfsRemoteBackupError(
                    Translatable("could not secure SSH key permissions: {error}", error=exc)
                ) from exc
            try:
                from .auth_helper import chmod_file_privileged

                chmod_file_privileged(str(path), mode)
            except Exception as priv_exc:  # noqa: BLE001 - surfaced below
                raise BtrfsRemoteBackupError(
                    Translatable("could not secure SSH key permissions: {error}", error=exc)
                ) from priv_exc


class RemoteSetupWizard:  # pragma: no cover - requires a display
    """Three-page wizard that provisions a remote SSH destination.

    Page 1 collects the destination values (host, port, backup user, path),
    page 2 the administrator connection and key material -- both prefilled
    with values guessed from the system and the current configuration -- and
    page 3 runs the remote setup and reports what happened.  On success
    ``result`` carries the values that worked for the setup.

    The values of the last run (never a password) are remembered and win
    over ``current``, so a retry after a failure starts from what was typed.
    Every page validates its fields while typing; Next stays disabled and
    the problem is shown in red until the page is usable.
    """

    def __init__(
        self,
        current: dict[str, Any] | None = None,
        retention: dict[str, int] | None = None,
        parent: Any = None,
    ) -> None:
        current = {key: value for key, value in (current or {}).items() if value}
        current.update(load_last_setup())
        retention = dict(retention or {})
        for name, value in PRESETS["balanced"]["retention"].items():
            retention.setdefault(name, value)
        self.retention = retention
        self.result: dict[str, Any] | None = None
        self.messages: list[str] = []
        self.warnings: list[str] = []
        self._running = False
        self._build(current, parent)

    # ---- construction --------------------------------------------------

    def _build(self, current: dict[str, Any], parent: Any) -> None:
        from PyQt6.QtCore import QObject, Qt, pyqtSignal
        from PyQt6.QtWidgets import (
            QFormLayout,
            QHBoxLayout,
            QLabel,
            QLineEdit,
            QPushButton,
            QSpinBox,
            QTextEdit,
            QVBoxLayout,
            QWizard,
            QWizardPage,
        )

        validator = self

        class _ValidatedPage(QWizardPage):
            """A page whose Next button follows the field validation."""

            def __init__(self, check: Any) -> None:
                super().__init__()
                self._check = check
                self.error_label = QLabel()
                self.error_label.setWordWrap(True)
                self.error_label.setTextFormat(Qt.TextFormat.PlainText)
                self.error_label.setStyleSheet("color: #b00020;")

            def isComplete(self) -> bool:  # noqa: N802 - Qt override
                return not self._check(validator._collect())

            def revalidate(self) -> None:
                problems = self._check(validator._collect())
                self.error_label.setText("\n".join(problems.values()))
                self.error_label.setVisible(bool(problems))
                self.completeChanged.emit()

        class _Wizard(QWizard):
            """Refuses to close (Esc, window close) while the setup runs."""

            def reject(self) -> None:
                if not validator._running:
                    super().reject()

        class _Bridge(QObject):
            """Carries worker-thread output to the GUI thread (queued)."""

            line = pyqtSignal(str)
            done = pyqtSignal(object)

        self._bridge = _Bridge()
        self._bridge.line.connect(self._append_log)
        self._bridge.done.connect(self._on_run_done)

        self.wizard = _Wizard(parent)
        self.wizard.setWindowTitle(_("Remote Setup Wizard"))
        self.wizard.resize(640, 480)
        from .window_state import remember_window

        remember_window(self.wizard, "remote-setup")

        host = str(current.get("host") or "")
        port = int(current.get("port") or 22)
        user = str(current.get("user") or DEFAULT_SSH_USER)
        path = str(current.get("path") or DEFAULT_DEST_PATH)
        key = str(current.get("key") or DEFAULT_SSH_KEY)
        admin_user = str(current.get("admin_user") or "")

        # Page 1: where the backups go.
        page_dest = _ValidatedPage(validate_destination)
        page_dest.setTitle(_("Backup Destination"))
        page_dest.setSubTitle(
            _("Where snapshots are stored on the remote host. The dedicated backup "
            "account is created on the destination during this wizard.")
        )
        dest_layout = QVBoxLayout(page_dest)
        dest_form = QFormLayout()
        self.edit_host = QLineEdit(host)
        self.edit_host.setPlaceholderText("backup.example.net")
        self.spin_port = QSpinBox()
        self.spin_port.setRange(1, 65535)
        self.spin_port.setValue(port)
        self.edit_user = QLineEdit(user)
        self.edit_path = QLineEdit(path)
        self.edit_path.setPlaceholderText(DEFAULT_DEST_PATH)
        dest_form.addRow(_("Remote Host:"), self.edit_host)
        dest_form.addRow(_("SSH Port:"), self.spin_port)
        dest_form.addRow(_("Backup User:"), self.edit_user)
        dest_form.addRow(_("Destination Path:"), self.edit_path)
        dest_layout.addLayout(dest_form)
        dest_layout.addWidget(page_dest.error_label)
        dest_layout.addStretch()

        # Page 2: how the receiver gets installed.  The host was asked on
        # page 1, so only the administrator account name is needed here.
        page_access = _ValidatedPage(validate_access)
        page_access.setTitle(_("Administrator Access"))
        page_access.setSubTitle(
            _("One administrator SSH session installs the canonical receiver, "
            "creates the backup account and validates sudoers. Normal backups "
            "never use this account.")
        )
        access_layout = QVBoxLayout(page_access)
        access_form = QFormLayout()
        self.edit_admin_user = QLineEdit(admin_user)
        self.edit_admin_user.setPlaceholderText(guess_admin_user())
        admin_key_guess = str(guess_private_key())
        self.edit_admin_key = QLineEdit(str(current.get("admin_key") or admin_key_guess))
        self.edit_admin_key.setPlaceholderText(admin_key_guess)
        self.btn_browse_admin_key = QPushButton(_("Browse…"))
        self.btn_browse_admin_key.clicked.connect(
            lambda: self._browse_key_file(self.edit_admin_key)
        )
        admin_key_box = QHBoxLayout()
        admin_key_box.addWidget(self.edit_admin_key)
        admin_key_box.addWidget(self.btn_browse_admin_key)

        self.edit_key = QLineEdit(key)
        self.btn_browse_key = QPushButton(_("Browse…"))
        self.btn_browse_key.clicked.connect(lambda: self._browse_key_file(self.edit_key))
        key_box = QHBoxLayout()
        key_box.addWidget(self.edit_key)
        key_box.addWidget(self.btn_browse_key)

        access_form.addRow(_("User name:"), self.edit_admin_user)
        access_form.addRow(_("Key file:"), admin_key_box)
        access_form.addRow(_("Runtime SSH key:"), key_box)
        access_layout.addLayout(access_form)
        access_layout.addWidget(page_access.error_label)
        hint = QLabel(
            _(
                "The key file is your personal private key, e.g. "
                "{path}. The runtime key is generated for the backup "
                "account if it does not exist yet."
            ).format(path=admin_key_guess)
        )
        hint.setWordWrap(True)
        hint.setStyleSheet("font-size: 8pt; color: gray;")
        access_layout.addWidget(hint)
        access_layout.addStretch()

        # Page 3: perform the setup.
        page_run = QWizardPage()
        page_run.setTitle(_("Install Remote Receiver"))
        page_run.setSubTitle(
            _("Review the summary, then run the remote setup. The working values "
            "are written back into the configuration afterwards.")
        )
        run_layout = QVBoxLayout(page_run)
        self.lbl_summary = QLabel()
        self.lbl_summary.setWordWrap(True)
        self.log = QTextEdit()
        self.log.setReadOnly(True)
        self.log.setPlaceholderText(_("Remote setup output appears here …"))
        self.btn_run = QPushButton(_("Run Remote Setup"))
        self.btn_run.clicked.connect(self._on_run)
        run_layout.addWidget(self.lbl_summary)
        run_layout.addWidget(self.btn_run)
        run_layout.addWidget(self.log)

        self.page_run = page_run
        self.wizard.addPage(page_dest)
        self.wizard.addPage(page_access)
        self.wizard.addPage(page_run)
        # The last step offers Back (values can still be corrected) but no
        # Cancel: at that point the only meaningful actions are running the
        # setup or stepping back.
        self.btn_finish = self.wizard.button(QWizard.WizardButton.FinishButton)
        self.btn_back = self.wizard.button(QWizard.WizardButton.BackButton)
        self.btn_cancel = self.wizard.button(QWizard.WizardButton.CancelButton)
        self.btn_finish.setEnabled(False)
        self.wizard.currentIdChanged.connect(self._on_page_changed)

        self._validated_pages = (page_dest, page_access)
        for edit in (
            self.edit_host,
            self.edit_user,
            self.edit_path,
            self.edit_admin_user,
            self.edit_admin_key,
            self.edit_key,
        ):
            edit.textChanged.connect(self._revalidate)
        self._revalidate()

    # ---- helpers -------------------------------------------------------

    def _revalidate(self, *_args: Any) -> None:
        for page in self._validated_pages:
            page.revalidate()

    def _on_page_changed(self, _page_id: int) -> None:
        on_run_page = self.wizard.currentPage() is self.page_run
        self.btn_cancel.setVisible(not on_run_page)
        self._update_summary()

    def _browse_key_file(self, edit: Any) -> None:
        from PyQt6.QtWidgets import QFileDialog

        file_path, _filter = QFileDialog.getOpenFileName(self.wizard, _("Select SSH Key File"))
        if file_path:
            edit.setText(file_path)

    def _update_summary(self) -> None:
        values = self._collect()
        admin = f"{values['admin_user']}@{values['host']}" if values["admin_user"] else "—"
        from html import escape

        rows = (
            (
                _("Host:"),
                _("{host} (port {port})").format(host=values["host"], port=values["port"]),
            ),
            (_("Backup user:"), values["user"]),
            (_("Destination path:"), values["path"]),
            (_("Administrator:"), admin),
            (_("Runtime SSH key:"), values["key"]),
        )
        self.lbl_summary.setText(
            "<br>".join(f"<b>{escape(label)}</b> {escape(value)}" for label, value in rows)
        )

    def _collect(self) -> dict[str, str]:
        return {
            "host": self.edit_host.text().strip(),
            "port": str(self.spin_port.value()),
            "user": self.edit_user.text().strip(),
            "path": self.edit_path.text().strip(),
            "admin_user": self.edit_admin_user.text().strip(),
            "admin_key": self.edit_admin_key.text().strip(),
            "key": self.edit_key.text().strip(),
        }

    def _validate(self, values: dict[str, str]) -> str | None:
        problems = {**validate_destination(values), **validate_access(values)}
        return next(iter(problems.values()), None)

    def _append_log(self, line: str) -> None:
        self.log.append(line)

    def _set_nav_enabled(self, enabled: bool) -> None:
        self.btn_back.setEnabled(enabled)
        self.btn_finish.setEnabled(enabled and self.result is not None)

    # ---- actions -------------------------------------------------------

    def _on_run(self) -> None:
        """Start the remote setup on a worker thread.

        SSH sessions, the remote installer and pkexec prompts take a while;
        running them here would freeze the window until they finish.  The
        worker reports log lines and its outcome through ``_bridge``.
        """
        import threading

        from PyQt6.QtWidgets import QMessageBox

        if self._running:
            return
        values = self._collect()
        problem = self._validate(values)
        if problem:
            QMessageBox.warning(self.wizard, _("Remote Setup"), problem)
            return
        save_last_setup(values)

        self._running = True
        self.result = None
        self.btn_run.setEnabled(False)
        self._set_nav_enabled(False)
        self._append_log(_("Starting remote setup …"))
        threading.Thread(
            target=self._run_worker, args=(values,), name="remote-setup", daemon=True
        ).start()

    def _run_worker(self, values: dict[str, str]) -> None:
        """Worker thread: no widget access, only ``_bridge`` signals."""
        from ..config import Destination

        def echo(line: object) -> None:
            self._bridge.line.emit(localized(line))

        try:
            key_path = generate_runtime_key(Path(values["key"]))
            echo(Translatable("Runtime SSH key ready: {path}", path=key_path))
            destination = Destination(
                type="ssh",
                path=Path(values["path"]),
                host=values["host"],
                port=int(values["port"]),
                user=values["user"],
                key=key_path,
                known_hosts=DEFAULT_SSH_KNOWN_HOSTS,
            )
            outcome: Any = run_remote_setup(
                admin=f"{values['admin_user']}@{values['host']}",
                admin_key=Path(values["admin_key"]).expanduser(),
                destination=destination,
                public_key=Path(f"{key_path}.pub"),
                retention=self.retention,
                verify=self._verify_destination,
                write_file=self._write_file_privileged,
                echo=echo,
            )
        except Exception as exc:  # noqa: BLE001 - surfaced in the log and dialog
            outcome = exc
        self._bridge.done.emit(outcome)

    def _on_run_done(self, outcome: Any) -> None:
        """GUI thread: show the outcome of the worker."""
        from PyQt6.QtWidgets import QMessageBox

        self._running = False
        if isinstance(outcome, BaseException):
            self.btn_run.setEnabled(True)
            self._set_nav_enabled(True)
            self._append_failure(outcome)
            QMessageBox.warning(
                self.wizard, _("Remote Setup Failed"), self._failure_html(outcome)
            )
            return

        result = outcome
        for line in result.messages:
            self._append_log(localized(line))
        for line in result.warnings:
            self._append_log(_("Warning: {message}").format(message=localized(line)))
        if result.errors:
            # The receiver is installed but the end-to-end check failed: the
            # setup is not complete, so no Finish and no success message.
            self.result = None
            self.btn_run.setEnabled(True)
            self._set_nav_enabled(True)
            error_text = "\n".join(localized(error) for error in result.errors)
            self._append_failure(
                RuntimeError(error_text), summary=_("Remote setup incomplete.")
            )
            QMessageBox.warning(
                self.wizard,
                _("Remote Setup Incomplete"),
                self._failure_html(RuntimeError(error_text)),
            )
            return
        self.result = dict(result.destination)
        self.messages = list(result.messages)
        self.warnings = list(result.warnings)
        self._append_log(_("Remote setup finished. Click Finish to update the configuration."))
        self._set_nav_enabled(True)

    @staticmethod
    def _failure_html(exc: BaseException) -> str:
        """Render a failure with the ROOT CAUSE line highlighted."""
        from html import escape

        parts = []
        for line in localized(exc).splitlines():
            if _is_error_line(line):
                parts.append(
                    f'<span style="color:#b00020; font-weight:bold">{escape(line)}</span>'
                )
            else:
                parts.append(escape(line))
        return "<br>".join(parts)

    def _append_failure(self, exc: BaseException, summary: str | None = None) -> None:
        """Log a failure with every error line highlighted in red/bold."""
        from html import escape

        summary = summary or _("Remote setup failed.")
        for line in localized(exc).splitlines():
            if _is_error_line(line):
                self.log.append(
                    f'<span style="color:#b00020; font-weight:bold">{escape(line)}</span>'
                )
            else:
                self._append_log(escape(line))
        self.log.append(
            f'<span style="color:#b00020; font-weight:bold">{escape(summary)}</span>'
        )

    @staticmethod
    def _verify_destination(destination: Any) -> None:
        """End-to-end check as the user that will really use the key.

        The runtime key is root-owned (0600), so a user-session GUI cannot
        read it and ssh would answer "Permission denied (publickey)" even
        though the key was just installed.  Use the privileged helper then.
        """
        key = destination.key
        if key is None or os.access(key, os.R_OK):
            from ..core.setup import test_destination_connection

            test_destination_connection(destination)
            return
        from .auth_helper import verify_destination_privileged

        verify_destination_privileged(destination_values(destination))

    @staticmethod
    def _write_file_privileged(path_str: str, content: str) -> None:
        from .auth_helper import write_file_privileged

        write_file_privileged(path_str, content)

    def exec(self) -> bool:
        """Run the wizard modally; True when the remote setup succeeded."""
        from PyQt6.QtWidgets import QDialog

        accepted = self.wizard.exec() == QDialog.DialogCode.Accepted
        return accepted and self.result is not None

    def show(self) -> None:
        self.wizard.show()

    def raise_(self) -> None:
        self.wizard.raise_()
        self.wizard.activateWindow()
