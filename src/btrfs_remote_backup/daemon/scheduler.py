"""Schedule handling.

Actual timing is delegated to a systemd timer -- it survives reboots, handles
missed runs via ``Persistent=true`` and is inspectable with standard tooling.
This module translates our config vocabulary into an ``OnCalendar`` expression
and writes it as a drop-in override, so the shipped unit stays untouched.

The daemon additionally applies the run conditions (AC power, metered network)
that systemd cannot express, immediately before starting a run.
"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path

from ..config import Config, Schedule
from ..errors import ConfigError

log = logging.getLogger(__name__)

TIMER_UNIT = "btrfs-remote-backup.timer"
OVERRIDE_DIR = Path("/etc/systemd/system/btrfs-remote-backup.timer.d")
OVERRIDE_FILE = OVERRIDE_DIR / "override.conf"

CALENDAR = {
    "hourly": "hourly",
    "daily": "daily",
}


def calendar_expression(schedule: Schedule) -> str | None:
    """``OnCalendar=`` value for a schedule, or ``None`` for manual mode."""
    if schedule.mode == "manual":
        return None
    if schedule.mode == "custom":
        if not schedule.custom:
            raise ConfigError("custom schedule requires an OnCalendar expression")
        return schedule.custom
    return CALENDAR[schedule.mode]


def render_override(schedule: Schedule) -> str:
    """The drop-in file contents for a schedule."""
    expression = calendar_expression(schedule)
    lines = [
        "# Managed by btrfs-remote-backup. Edit via the GUI or config.toml.",
        "[Timer]",
        "OnCalendar=",
    ]
    if expression:
        lines.append(f"OnCalendar={expression}")
        lines.append("Persistent=true")
    return "\n".join(lines) + "\n"


def write_timer_override(mode: str, custom: str | None = None) -> Path:
    """Write and activate the timer drop-in for ``mode``."""
    schedule = Schedule(mode=mode, custom=custom)
    schedule.validate()
    OVERRIDE_DIR.mkdir(parents=True, exist_ok=True)
    OVERRIDE_FILE.write_text(render_override(schedule))
    reload_systemd()
    if schedule.mode == "manual":
        systemctl("stop", TIMER_UNIT)
        systemctl("disable", TIMER_UNIT)
    else:
        systemctl("enable", "--now", TIMER_UNIT)
    return OVERRIDE_FILE


def systemctl(*args: str) -> bool:
    try:
        subprocess.run(  # noqa: S603
            ["systemctl", *args], check=True, capture_output=True, text=True
        )
        return True
    except (OSError, subprocess.CalledProcessError) as exc:
        log.warning("systemctl %s failed: %s", " ".join(args), exc)
        return False


def reload_systemd() -> bool:
    return systemctl("daemon-reload")


# ---- run conditions -----------------------------------------------------


def on_ac_power() -> bool:
    """True when the machine is not running on battery.

    Desktops have no battery, so absence of power supply information is treated
    as "mains powered".
    """
    base = Path("/sys/class/power_supply")
    if not base.is_dir():
        return True
    for supply in base.iterdir():
        type_file = supply / "type"
        online = supply / "online"
        if type_file.is_file() and online.is_file():
            if type_file.read_text().strip() == "Mains":
                return online.read_text().strip() == "1"
    return True


def network_is_metered() -> bool:
    """Ask NetworkManager whether the active connection is metered."""
    try:
        result = subprocess.run(  # noqa: S603
            ["nmcli", "-t", "-f", "GENERAL.METERED", "general"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return "yes" in result.stdout.lower()


def active_networks() -> list[tuple[str, str]] | None:
    """Return active ``(type, connection)`` pairs from NetworkManager.

    ``None`` means NetworkManager is unavailable.  A missing optional network
    tool must not make a local-destination backup unusable; callers therefore
    treat it as unknown/allowed and show a diagnostic rather than pretending
    that a specific SSID was verified.
    """
    try:
        result = subprocess.run(  # noqa: S603
            ["nmcli", "-t", "-f", "TYPE,STATE,CONNECTION", "device"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    networks: list[tuple[str, str]] = []
    for line in result.stdout.splitlines():
        # Connection names may contain escaped colons.  We only need the first
        # two fields and use rsplit for the connection field.
        fields = line.split(":", 2)
        if len(fields) != 3 or fields[1].lower() not in {"connected", "activated"}:
            continue
        networks.append((fields[0].lower(), fields[2].replace("\\:", ":")))
    return networks


def network_matches(requirement: str) -> bool | None:
    """Match ``any``, ``ethernet``, ``offline``, or an SSID/name.

    ``None`` means the optional NetworkManager query was unavailable.
    """
    requirement = (requirement or "any").strip()
    if requirement == "offline":
        return True
    networks = active_networks()
    if networks is None:
        return None
    if requirement == "any":
        return bool(networks)
    if requirement == "ethernet":
        return any(kind in {"ethernet", "802-3-ethernet"} for kind, _name in networks)
    if requirement.startswith("wifi:"):
        requirement = requirement[5:]
    return any(name == requirement for _kind, name in networks)


def should_run_now(config: Config) -> tuple[bool, str]:
    """Evaluate the config's run conditions.

    Returns ``(allowed, reason)``; ``reason`` explains a refusal.
    """
    schedule = config.schedule
    if schedule.on_ac_only and not on_ac_power():
        return False, "running on battery"
    network_match = network_matches(schedule.require_network)
    if network_match is False:
        return False, f"required network is unavailable: {schedule.require_network}"
    if schedule.skip_if_metered and network_is_metered():
        return False, "network connection is metered"
    return True, ""
