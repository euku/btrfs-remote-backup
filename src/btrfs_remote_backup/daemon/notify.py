"""Desktop notifications from the (root) daemon.

The daemon has no session bus, so it does not notify directly -- the tray applet
does, using KNotification, driven by our D-Bus signals.  This module is the
fallback for headless setups: it logs to the journal and, when a session bus is
reachable, sends a plain freedesktop notification.
"""

from __future__ import annotations

import logging
import subprocess

log = logging.getLogger(__name__)


def should_notify(policy: str, is_error: bool) -> bool:
    if policy == "never":
        return False
    if policy == "errors":
        return is_error
    return True


def notify(summary: str, body: str = "", *, is_error: bool = False) -> bool:
    """Best-effort desktop notification; never raises."""
    icon = "dialog-error" if is_error else "document-save"
    try:
        subprocess.run(  # noqa: S603
            ["notify-send", "-a", "btrfs-remote-backup", "-i", icon, summary, body],
            check=False,
            capture_output=True,
            timeout=5,
        )
        return True
    except (OSError, subprocess.SubprocessError) as exc:
        log.debug("notify-send unavailable: %s", exc)
        return False
