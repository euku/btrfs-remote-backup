"""polkit authorisation.

The daemon runs as root, so every D-Bus entry point must decide whether the
*caller* is allowed to perform the action.  We ask polkit, which gives KDE users
the native authentication dialog and lets distributors/administrators retune the
policy without touching our code.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass

from ..errors import BtrfsRemoteBackupError

log = logging.getLogger(__name__)

ACTION_BACKUP = "org.btrfs.remotebackup.backup-now"
ACTION_RESTORE = "org.btrfs.remotebackup.restore"
ACTION_CONFIGURE = "org.btrfs.remotebackup.configure"

POLKIT_BUS = "org.freedesktop.PolicyKit1"
POLKIT_PATH = "/org/freedesktop/PolicyKit1/Authority"
POLKIT_IFACE = "org.freedesktop.PolicyKit1.Authority"

ALLOW_INTERACTION = 1


class NotAuthorized(BtrfsRemoteBackupError):
    """The caller is not permitted to perform this action."""


@dataclass
class PolkitAuthorizer:
    """Checks actions against polkit for the calling process.

    ``enabled=False`` bypasses all checks; used for ``--no-polkit`` (useful on
    systems without polkit, and in tests).
    """

    bus: object | None = None
    enabled: bool = True
    caller_pid: int | None = None

    async def check(self, action: str) -> None:
        if not self.enabled:
            return
        if self.bus is None:
            # Without a bus connection we can only allow root.
            if os.geteuid() == 0:
                return
            raise NotAuthorized(f"cannot verify authorisation for {action}")

        authorized = await self._ask_polkit(action)
        if not authorized:
            raise NotAuthorized(
                f"not authorized for {action}; ask an administrator or adjust "
                f"the polkit policy"
            )

    async def _ask_polkit(self, action: str) -> bool:
        from dbus_fast import Variant

        introspection = await self.bus.introspect(POLKIT_BUS, POLKIT_PATH)
        proxy = self.bus.get_proxy_object(POLKIT_BUS, POLKIT_PATH, introspection)
        authority = proxy.get_interface(POLKIT_IFACE)

        pid = self.caller_pid if self.caller_pid is not None else os.getpid()
        subject = (
            "unix-process",
            {
                "pid": Variant("u", pid),
                "start-time": Variant("t", 0),
            },
        )
        try:
            result = await authority.call_check_authorization(
                subject, action, {}, ALLOW_INTERACTION, ""
            )
        except Exception as exc:  # noqa: BLE001 - polkit absent or refusing
            log.warning("polkit check for %s failed: %s", action, exc)
            return os.geteuid() == 0
        is_authorized = result[0] if isinstance(result, (list, tuple)) else result
        return bool(is_authorized)
