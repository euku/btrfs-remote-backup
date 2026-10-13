"""Logging to the systemd journal, plus an audit trail of user actions.

Every component logs to stderr for the person watching a terminal, but stderr
of a CLI run or a desktop-launched tray is gone afterwards.  This module sends
the same records to journald through its native socket, so ``journalctl``
shows all components in one place, each under its own ``SYSLOG_IDENTIFIER``.

The native protocol is spoken directly instead of depending on
``systemd-python``: it is a single datagram of ``KEY=value`` lines, and the
package must keep working (silently, without a journal) in containers, CI and
non-systemd systems.

User actions that change something -- a backup request, a restore, a saved
configuration, a remote setup -- are logged through :func:`audited` on the
``btrfs_remote_backup.audit`` logger.  Audit records always reach the journal,
even when ``--quiet`` hides informational output on the console, and carry a
fixed ``MESSAGE_ID`` so they can be filtered as one stream.
"""

from __future__ import annotations

import logging
import os
import pwd
import socket
import struct
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

JOURNAL_SOCKET = "/run/systemd/journal/socket"
#: Set (to anything non-empty) to keep a process from writing to the journal.
#: The unit tests use it so that test runs never land in the real journal.
DISABLE_ENV = "BTRFS_REMOTE_BACKUP_NO_JOURNAL"

AUDIT_LOGGER = "btrfs_remote_backup.audit"
#: ``journalctl MESSAGE_ID=<this>`` lists every recorded user action.
AUDIT_MESSAGE_ID = "6b1f2c3a9d7e4f8a8c5b0e2d4a7f9c13"

#: journald accepts large datagrams, but a single huge record (e.g. a full
#: command output) is not worth an EMSGSIZE; cut the message instead.
MAX_MESSAGE_BYTES = 48 * 1024

#: Extra journal fields travel on a log record under this attribute.
FIELDS_ATTR = "journal_fields"

log = logging.getLogger(__name__)
audit_log = logging.getLogger(AUDIT_LOGGER)


def _priority(levelno: int) -> int:
    """Map a logging level onto a syslog priority."""
    if levelno >= logging.CRITICAL:
        return 2
    if levelno >= logging.ERROR:
        return 3
    if levelno >= logging.WARNING:
        return 4
    if levelno >= logging.INFO:
        return 6
    return 7


def encode_fields(fields: Mapping[str, object]) -> bytes:
    """Serialize fields in journald's native datagram format.

    Single-line values are sent as ``KEY=value``; a value containing a newline
    uses the binary framing (``KEY``, newline, 64-bit little-endian length,
    data, newline), which is how journald keeps tracebacks in one record.
    """
    chunks: list[bytes] = []
    for key, value in fields.items():
        if value is None:
            continue
        data = value if isinstance(value, bytes) else str(value).encode("utf-8", "replace")
        name = key.encode("ascii")
        if b"\n" in data:
            chunks.append(name + b"\n" + struct.pack("<Q", len(data)) + data + b"\n")
        else:
            chunks.append(name + b"=" + data + b"\n")
    return b"".join(chunks)


def _field_name(key: str) -> str:
    """Journal field names are upper-case ASCII letters, digits and ``_``."""
    name = "".join(ch if ch.isalnum() else "_" for ch in key.upper())
    return name.lstrip("_") or "FIELD"


class JournalHandler(logging.Handler):
    """A ``logging`` handler that writes records to the systemd journal.

    It never raises: without a journal (containers, CI, other init systems)
    records are dropped and the console handler remains the only output.
    """

    def __init__(
        self,
        identifier: str,
        socket_path: str | None = None,
        level: int = logging.NOTSET,
        fallback: Any = None,
    ) -> None:
        super().__init__(level)
        self.identifier = identifier
        self.socket_path = socket_path or JOURNAL_SOCKET
        #: Stream for records the socket refused.  Only for services whose
        #: stderr is the journal stream; never for a pipe that could fill up.
        self.fallback = fallback
        self._sock: socket.socket | None = None

    def build_fields(self, record: logging.LogRecord) -> dict[str, object]:
        message = record.getMessage()
        if record.exc_info:
            message += "\n" + logging.Formatter().formatException(record.exc_info)
        encoded = message.encode("utf-8", "replace")
        if len(encoded) > MAX_MESSAGE_BYTES:
            message = encoded[:MAX_MESSAGE_BYTES].decode("utf-8", "ignore") + " …[truncated]"
        fields: dict[str, object] = {
            "MESSAGE": message,
            "PRIORITY": _priority(record.levelno),
            "SYSLOG_IDENTIFIER": self.identifier,
            "LOGGER": record.name,
            "CODE_FILE": record.pathname,
            "CODE_LINE": record.lineno,
            "CODE_FUNC": record.funcName,
        }
        extra = getattr(record, FIELDS_ATTR, None)
        if isinstance(extra, Mapping):
            for key, value in extra.items():
                fields[_field_name(key)] = value
        return fields

    def emit(self, record: logging.LogRecord) -> None:
        try:
            payload = encode_fields(self.build_fields(record))
            if self._sock is None:
                self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            self._sock.sendto(payload, self.socket_path)
        except Exception:  # noqa: BLE001 - logging must never break the program
            if self.fallback is not None:
                try:
                    self.fallback.write(
                        f"{record.levelname} {record.name}: {record.getMessage()}\n"
                    )
                    self.fallback.flush()
                except Exception:  # noqa: BLE001
                    pass

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        super().close()


def journal_available(socket_path: str | None = None) -> bool:
    """True when journald is running and this process may log to it."""
    if os.environ.get(DISABLE_ENV):
        return False
    return os.path.exists(socket_path or JOURNAL_SOCKET)


def stderr_is_journal(stream: Any = None) -> bool:
    """True when stderr is already connected to the journal.

    systemd sets ``JOURNAL_STREAM=<device>:<inode>`` for services (and some
    desktops for launched applications).  When it matches stderr, everything
    printed there is already journaled, so a second handler would duplicate
    every record.
    """
    value = os.environ.get("JOURNAL_STREAM", "")
    device, _, inode = value.partition(":")
    if not device.isdigit() or not inode.isdigit():
        return False
    stream = sys.stderr if stream is None else stream
    try:
        st = os.fstat(stream.fileno())
    except (AttributeError, OSError, ValueError):
        return False
    return st.st_dev == int(device) and st.st_ino == int(inode)


def setup_logging(
    identifier: str,
    *,
    console_level: int = logging.INFO,
    journal_level: int = logging.INFO,
    console_formatter: logging.Formatter | None = None,
    socket_path: str | None = None,
) -> None:
    """Configure the root logger for one component.

    The console handler keeps the component's familiar stderr output at
    ``console_level``.  The journal gets ``journal_level`` (normally INFO,
    independent of ``--quiet``) so audit records and history survive the
    terminal.  When stderr already is the journal (a systemd service), the
    native handler replaces the console one instead of duplicating it.
    """
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
        handler.close()

    handlers: list[logging.Handler] = []
    to_journal = journal_available(socket_path)
    if to_journal and stderr_is_journal():
        # stderr *is* the journal: log natively there (with structured fields
        # and the right identifier) and keep the console quiet.
        # If the socket refuses a record, stderr still reaches the journal.
        handlers.append(
            JournalHandler(identifier, socket_path, level=journal_level, fallback=sys.stderr)
        )
    else:
        console = logging.StreamHandler(sys.stderr)
        console.setLevel(console_level)
        console.setFormatter(
            console_formatter or logging.Formatter("%(levelname)s %(name)s: %(message)s")
        )
        handlers.append(console)
        if to_journal:
            handlers.append(JournalHandler(identifier, socket_path, level=journal_level))

    for handler in handlers:
        root.addHandler(handler)
    root.setLevel(min(handler.level for handler in handlers))


# ---- audit trail of user actions ---------------------------------------


def _user_name(uid: int) -> str:
    try:
        return pwd.getpwuid(uid).pw_name
    except (KeyError, OverflowError):
        return str(uid)


def actor() -> str:
    """Describe who acted: the login behind sudo/pkexec, not just root.

    journald records the process UID itself (``_UID``), which is 0 under
    sudo; the message names the person who asked for the change.
    """
    me = _user_name(os.getuid())
    sudo_user = os.environ.get("SUDO_USER")
    if sudo_user and sudo_user != me:
        return f"{sudo_user} (via sudo as {me})"
    pkexec_uid = os.environ.get("PKEXEC_UID", "")
    if pkexec_uid.isdigit() and int(pkexec_uid) != os.getuid():
        return f"{_user_name(int(pkexec_uid))} (via pkexec as {me})"
    return me


def _render(value: object) -> str:
    if isinstance(value, (list, tuple, set)):
        return ",".join(_render(item) for item in value) or "-"
    text = str(value)
    return text if text and not any(ch.isspace() for ch in text) else repr(text)


@dataclass
class AuditRecord:
    """One user action; the caller may set ``outcome`` before it is logged."""

    action: str
    details: dict[str, object] = field(default_factory=dict)
    outcome: str = "ok"

    def message(self) -> str:
        parts = [f"user action {self.action}: {self.outcome}"]
        details = " ".join(
            f"{key}={_render(value)}" for key, value in self.details.items() if value is not None
        )
        if details:
            parts.append(details)
        parts.append(f"by {actor()}")
        return " ".join(parts)


def audit(action: str, outcome: str = "ok", **details: object) -> None:
    """Record one completed user action that changed something.

    Never pass secrets: log paths, names and settings, not passwords, key
    material or whole configuration files.
    """
    _emit(AuditRecord(action, dict(details), outcome))


def _emit(record: AuditRecord) -> None:
    failed = record.outcome != "ok"
    fields = {
        "MESSAGE_ID": AUDIT_MESSAGE_ID,
        "BRB_ACTION": record.action,
        "BRB_OUTCOME": record.outcome,
        "BRB_ACTOR": actor(),
    }
    audit_log.log(
        logging.WARNING if failed else logging.INFO,
        "%s",
        record.message(),
        extra={FIELDS_ATTR: fields},
    )


@contextmanager
def audited(action: str, **details: object) -> Iterator[AuditRecord]:
    """Log ``action`` once it finished, with ``ok`` or the failure.

    ``with audited("restore", source=name) as record: ...`` -- the body can
    refine ``record.outcome`` (for example ``"refused"``) or add details.
    """
    record = AuditRecord(action, dict(details))
    try:
        yield record
    except BaseException as exc:
        reason = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
        record.outcome = f"failed ({reason})"
        _emit(record)
        raise
    _emit(record)
