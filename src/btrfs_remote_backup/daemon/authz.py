"""polkit authorisation.

The daemon runs as root, so every D-Bus entry point must decide whether the
*caller* is allowed to perform the action.  We ask polkit, which gives KDE users
the native authentication dialog and lets distributors/administrators retune the
policy without touching our code.

The subject is the caller's unique bus name (polkit's ``system-bus-name``):
polkit resolves it to the process, user and session through the bus daemon
itself, which is race-free -- unlike a PID that could be reused.  dbus-fast
does not hand the calling message to a method, so ``dbus_service`` records
the sender in :data:`CALLER` before each call is dispatched.
"""

from __future__ import annotations

import logging
import os
from contextvars import ContextVar
from dataclasses import dataclass

from ..errors import BtrfsRemoteBackupError

log = logging.getLogger(__name__)

ACTION_BACKUP = "io.github.euku.btrfsremotebackup.backup-now"
ACTION_RESTORE = "io.github.euku.btrfsremotebackup.restore"
ACTION_CONFIGURE = "io.github.euku.btrfsremotebackup.configure"

POLKIT_BUS = "org.freedesktop.PolicyKit1"
POLKIT_PATH = "/org/freedesktop/PolicyKit1/Authority"
POLKIT_IFACE = "org.freedesktop.PolicyKit1.Authority"

ALLOW_INTERACTION = 1

DBUS_BUS = "org.freedesktop.DBus"
DBUS_PATH = "/org/freedesktop/DBus"

#: Unique bus name (``:1.42``) of the client whose method call is being
#: handled; ``None`` outside a D-Bus call.
CALLER: ContextVar[str | None] = ContextVar("btrfs_remote_backup_caller", default=None)


class NotAuthorized(BtrfsRemoteBackupError):
    """The caller is not permitted to perform this action."""


@dataclass
class PolkitAuthorizer:
    """Checks actions against polkit for the calling D-Bus client.

    ``enabled=False`` bypasses all checks; used for ``--no-polkit`` (useful on
    systems without polkit, and in tests).
    """

    bus: object | None = None
    enabled: bool = True

    async def check(self, action: str) -> None:
        if not self.enabled:
            return
        if self.bus is None:
            # Without a bus connection we can only allow root.
            if os.geteuid() == 0:
                return
            raise NotAuthorized(f"cannot verify authorisation for {action}")

        caller = CALLER.get()
        if not caller:
            # Never fall back to asking about ourselves: the daemon is root,
            # so that would authorize every caller.
            raise NotAuthorized(f"cannot identify the caller of {action}")
        authorized = await self._ask_polkit(action, caller)
        if not authorized:
            raise NotAuthorized(
                f"not authorized for {action}; ask an administrator or adjust "
                f"the polkit policy"
            )

    async def caller_uid(self) -> int | None:
        """The Unix user of the calling D-Bus client, as the bus daemon knows it.

        For what is done *for* the caller, such as creating a restore folder in
        their home -- never for authorization, which is polkit's.  ``None``
        when it cannot be determined.
        """
        caller = CALLER.get()
        if self.bus is None or not caller:
            return None
        from dbus_fast import Message, MessageType

        try:
            reply = await self.bus.call(
                Message(
                    destination=DBUS_BUS,
                    path=DBUS_PATH,
                    interface=DBUS_BUS,
                    member="GetConnectionUnixUser",
                    signature="s",
                    body=[caller],
                )
            )
        except Exception as exc:  # noqa: BLE001 - the caller may have gone
            log.warning("could not look up the user of %s: %s", caller, exc)
            return None
        if reply is None or reply.message_type != MessageType.METHOD_RETURN or not reply.body:
            return None
        return int(reply.body[0])

    async def _ask_polkit(self, action: str, caller: str) -> bool:
        from dbus_fast import Variant

        subject = ("system-bus-name", {"name": Variant("s", caller)})
        try:
            introspection = await self.bus.introspect(POLKIT_BUS, POLKIT_PATH)
            proxy = self.bus.get_proxy_object(POLKIT_BUS, POLKIT_PATH, introspection)
            authority = proxy.get_interface(POLKIT_IFACE)
            result = await authority.call_check_authorization(
                subject, action, {}, ALLOW_INTERACTION, ""
            )
        except Exception as exc:  # noqa: BLE001 - polkit absent or refusing
            # Fail closed.  Systems without polkit run the daemon with
            # --no-polkit instead.
            log.warning("polkit check for %s failed, denying: %s", action, exc)
            return False
        is_authorized = result[0] if isinstance(result, (list, tuple)) else result
        return bool(is_authorized)
