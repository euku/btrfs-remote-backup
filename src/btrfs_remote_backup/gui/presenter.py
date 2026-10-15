"""Presentation logic for the tray applet.

Deliberately free of Qt so it can be unit-tested: it maps daemon status onto
icon names, tooltips and menu state.  The Qt view (:mod:`.tray`) is a thin shell
that renders whatever this module computes.

Icon names come from the icon theme -- never bundled pixmaps -- so the applet
follows the user's Breeze/Papirus/whatever theme automatically.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

from ..core.space import format_space, space_from_status
from ..i18n import N_, _

# KStatusNotifierItem statuses.
SNI_PASSIVE = "Passive"
SNI_ACTIVE = "Active"
SNI_NEEDS_ATTENTION = "NeedsAttention"

ICON_IDLE = "document-save-symbolic"
ICON_RUNNING = "view-refresh-symbolic"
ICON_WARNING = "dialog-warning-symbolic"
ICON_ERROR = "dialog-error-symbolic"
ICON_PAUSED = "media-playback-pause-symbolic"

STALE_AFTER_HOURS = 48


@dataclass(frozen=True)
class TrayView:
    """Everything the Qt layer needs to draw the tray icon."""

    icon: str
    status: str
    title: str
    tooltip: str
    can_backup: bool = True
    can_cancel: bool = False
    is_paused: bool = False
    #: The running transfer is held by the user (PauseTransfer).
    is_transfer_paused: bool = False
    #: Human-readable destination health line ("" while unchecked).
    destination_info: str = ""
    #: True when the daemon reports a source needs a full send and the user
    #: must confirm one.  The tray/status window should label the backup
    #: action accordingly and prompt before sending.
    needs_full_send: bool = False
    #: When needs_full_send is True, a human-readable explanation.
    full_send_reason: str = ""
    #: The daemon has no configuration yet: nothing to back up or pause.
    needs_setup: bool = False

    def as_dict(self) -> dict[str, str]:
        return {"icon": self.icon, "status": self.status, "tooltip": self.tooltip}


def destination_info(status: dict[str, str]) -> str:
    """Render the daemon's destination health check for display."""
    check = status.get("destination_check", "")
    if check == "reachable":
        warning = status.get("destination_error", "")
        if warning:
            return _("Destination: reachable (warning: {warning})").format(
                warning=warning.splitlines()[0]
            )
        return _("Destination: reachable")
    if check == "failed":
        error = status.get("destination_error", "")
        first = error.splitlines()[0] if error else _("unknown error")
        return _("Destination check failed: {error}").format(error=first)
    return ""


def space_info(status: dict[str, str], now: datetime | None = None) -> str:
    """The destination space the receiver reported last ("" while unknown).

    The figures are cached, so the line says how old they are.
    """
    space = space_from_status(status)
    if space is None:
        return ""
    return _("Backup disk: {space} (checked: {age})").format(
        space=format_space(space), age=humanize_age(space.checked, now or datetime.now())
    )


def schedule_warning(status: dict[str, str]) -> str:
    """Why automatic backups are off although a schedule is set ("" if not)."""
    error = status.get("schedule_error", "")
    if not error:
        return ""
    return _("Automatic backups are off: {error}").format(error=error.splitlines()[0])


def humanize_age(moment: datetime | None, now: datetime) -> str:
    """'42 minutes ago', 'Yesterday, 14:05', 'Never'."""
    if moment is None:
        return _("Never")
    delta = now - moment
    seconds = delta.total_seconds()
    if seconds < 0:
        return moment.strftime("%H:%M")
    if seconds < 60:
        return _("Just now")
    if seconds < 3600:
        minutes = int(seconds // 60)
        if minutes == 1:
            return _("1 minute ago")
        return _("{count} minutes ago").format(count=minutes)
    if seconds < 86400 and moment.date() == now.date():
        hours = int(seconds // 3600)
        if hours == 1:
            return _("1 hour ago")
        return _("{count} hours ago").format(count=hours)
    if (now.date() - moment.date()).days == 1:
        return _("Yesterday, {time}").format(time=f"{moment:%H:%M}")
    if seconds < 7 * 86400:
        days = (now.date() - moment.date()).days
        return _("{count} days ago").format(count=days)
    # The format itself is translated: month names from strftime would
    # follow the C locale, not the configured language.
    return moment.strftime(_("%d %b %Y, %H:%M"))


def humanize_bytes(count: int) -> str:
    value = float(count)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(value) < 1024 or unit == "TB":
            precision = 0 if unit == "B" or value >= 100 else 1
            return f"{value:.{precision}f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"  # pragma: no cover - unreachable


def humanize_duration(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60} min"
    hours, remainder = divmod(seconds, 3600)
    return f"{hours} h {remainder // 60} min"


def build_view(status: dict[str, str], now: datetime | None = None) -> TrayView:
    """Map a ``GetStatus`` dictionary onto tray presentation."""
    view = _build_view(status, now or datetime.now())
    tooltip = view.tooltip
    info = destination_info(status)
    if status.get("destination_check") == "failed" and info and info not in tooltip:
        tooltip = f"{tooltip}\n{info}"
    warning = schedule_warning(status)
    if warning and warning not in tooltip:
        tooltip = f"{tooltip}\n{warning}"
    return replace(view, tooltip=tooltip, destination_info=info)


def _build_view(status: dict[str, str], now: datetime) -> TrayView:
    state = status.get("state", "idle")
    last_success = _parse(status.get("last_success", ""))
    paused_until = _parse(status.get("paused_until", ""))
    last_error = status.get("last_error", "")

    if state == "setup-required":
        return TrayView(
            icon=ICON_WARNING,
            status=SNI_NEEDS_ATTENTION,
            title=_("Setup required"),
            tooltip=_("Backups are not set up yet. Run the setup wizard to configure them."),
            can_backup=False,
            needs_setup=True,
        )

    if state == "running":
        source = status.get("source", "")
        message = status.get("message", "")
        current = int(status.get("current") or 0)
        total = int(status.get("total") or 0)
        detail = message
        if total > 0:
            detail = _("{done} of {total}").format(
                done=humanize_bytes(current), total=humanize_bytes(total)
            )
        transfer_paused = status.get("transfer_paused") == "true"
        if transfer_paused:
            title = (
                _("Backup of {source} paused").format(source=source)
                if source
                else _("Backup paused")
            )
            detail = _("Transfer paused")
        else:
            title = (
                _("Backing up {source}").format(source=source) if source else _("Backing up")
            )
        return TrayView(
            icon=ICON_PAUSED if transfer_paused else ICON_RUNNING,
            status=SNI_ACTIVE,
            title=title,
            tooltip=f"{title} — {detail}" if detail else title,
            can_backup=False,
            can_cancel=True,
            is_transfer_paused=transfer_paused,
        )

    if state == "error":
        first = last_error.splitlines()[0] if last_error else _("Unknown error")
        ever_ran = last_success is not None or status.get("ever_ran") == "true"
        if not ever_ran:
            # A failed setup or a first run that never completed is not a
            # "failed backup" -- nothing has actually run yet.
            return TrayView(
                icon=ICON_WARNING,
                status=SNI_NEEDS_ATTENTION,
                title=_("Backup has never run"),
                tooltip=_("Backup has never run: {error}").format(error=first),
            )
        return TrayView(
            icon=ICON_ERROR,
            status=SNI_NEEDS_ATTENTION,
            title=_("Backup failed"),
            tooltip=_("Backup failed: {error}").format(error=first),
        )

    if state == "needs-attention":
        first = last_error.splitlines()[0] if last_error else _("Action required")
        needs_full = "needs-full-send" in last_error or "a full send is required" in last_error
        return TrayView(
            icon=ICON_WARNING,
            status=SNI_NEEDS_ATTENTION,
            title=_("Full send required") if needs_full else _("Action required"),
            tooltip=first,
            needs_full_send=needs_full,
            full_send_reason=last_error,
        )

    if state == "paused":
        tooltip = (
            _("Automatic backups are paused until {time}").format(time=f"{paused_until:%H:%M}")
            if paused_until
            else _("Automatic backups are paused")
        )
        return TrayView(
            icon=ICON_PAUSED,
            status=SNI_PASSIVE,
            title=_("Backups paused"),
            tooltip=tooltip,
            is_paused=True,
        )

    age = humanize_age(last_success, now)
    if last_success is None or now - last_success > timedelta(hours=STALE_AFTER_HOURS):
        reason = (
            _("No backup yet")
            if last_success is None
            else _("Last backup: {age}").format(age=age)
        )
        return TrayView(
            icon=ICON_WARNING,
            status=SNI_NEEDS_ATTENTION,
            title=_("Backup out of date"),
            tooltip=reason,
        )

    return TrayView(
        icon=ICON_IDLE,
        status=SNI_PASSIVE,
        title=_("Backups up to date"),
        tooltip=_("Last backup: {age}").format(age=age),
    )


@dataclass
class MenuModel:
    """The context menu, as data."""

    last_backup_label: str
    can_backup: bool
    can_cancel: bool
    is_paused: bool
    needs_full_send: bool = False
    #: No configuration yet: there is nothing to restore, list or pause.
    needs_setup: bool = False
    pause_options: tuple[tuple[str, int], ...] = field(
        default=(
            (N_("For 1 hour"), 60),
            (N_("Until tomorrow"), 720),
            (N_("Until re-enabled"), 0),
        )
    )

    def entries(self) -> list[tuple[str, str, bool]]:
        """``(action_id, label, enabled)`` triples in display order."""
        backup_label = _("Back Up Now (Full Send)…") if self.needs_full_send else _("Back Up Now")
        items: list[tuple[str, str, bool]] = [
            ("header", self.last_backup_label, False),
            ("status", _("Status & Overview…"), True),
            ("backup", backup_label, self.can_backup),
        ]
        if self.can_cancel:
            items.append(("cancel", _("Cancel Backup"), True))
        items += [
            ("restore", _("Restore Files…"), not self.can_cancel and not self.needs_setup),
            ("history", _("Snapshot History…"), not self.needs_setup),
            ("settings", _("Settings…"), True),
        ]
        if self.is_paused:
            items.append(("resume", _("Resume Automatic Backups"), True))
        else:
            items.append(("pause", _("Pause Automatic Backups"), not self.needs_setup))
        items.append(("quit", _("Quit"), True))
        return items


_FULL_SEND_SOURCE = re.compile(r"a full send is required for '([^']+)'")


@dataclass(frozen=True)
class StatusButtons:
    """Which control buttons the status window shows."""

    backup: bool = False
    cancel: bool = False
    #: Hold / continue the running transfer.
    pause_transfer: bool = False
    resume_transfer: bool = False
    #: Suspend / re-enable scheduled runs (only while idle).
    pause_schedule: bool = False
    resume_schedule: bool = False


def status_buttons(view: TrayView, reachable: bool = True) -> StatusButtons:
    """Button state for the status window.

    While a backup runs, "pause" means the transfer itself; otherwise it
    means the schedule.  Nothing is offered while the service is unreachable.
    """
    if not reachable or view.needs_setup:
        return StatusButtons()
    running = view.can_cancel
    return StatusButtons(
        backup=view.can_backup,
        cancel=running,
        pause_transfer=running and not view.is_transfer_paused,
        resume_transfer=running and view.is_transfer_paused,
        pause_schedule=not running and not view.is_paused,
        resume_schedule=not running and view.is_paused,
    )


def full_send_sources(last_error: str) -> list[str]:
    """Names of the sources whose last run stopped for a full-send decision.

    Only these should be re-run with a full send: forcing it for every source
    would re-send ones that still have a valid incremental parent.
    """
    return list(dict.fromkeys(_FULL_SEND_SOURCE.findall(last_error)))


def build_menu(status: dict[str, str], now: datetime | None = None) -> MenuModel:
    now = now or datetime.now()
    view = build_view(status, now)
    last_success = _parse(status.get("last_success", ""))
    return MenuModel(
        last_backup_label=_("Last backup: {age}").format(age=humanize_age(last_success, now)),
        can_backup=view.can_backup,
        can_cancel=view.can_cancel,
        is_paused=view.is_paused,
        needs_full_send=view.needs_full_send,
        needs_setup=view.needs_setup,
    )


def _parse(value: str) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None
