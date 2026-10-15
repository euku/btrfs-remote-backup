"""Space on the backup filesystem, as last seen at the end of an action.

The figures come from ``btrfs filesystem usage -b``: ``Device size``,
``Used`` and ``Free (estimated)``.  Unlike ``df`` this accounts for the
filesystem's RAID profiles and unallocated space when estimating what still
fits.  For an SSH destination the receiver runs it and appends a
``SPACE <size> <used> <avail>`` frame to its line-based responses, so every
check, backup, listing or prune refreshes the figures without an extra SSH
session; a local destination runs it after the same actions.

The figures are cached in a small JSON file next to the state database
because several processes reach the destination: the daemon (backups, health
checks, listings, restores) and the CLI (``check``, ``list``, ``prune``).  The
daemon shows the cache in ``GetStatus``, ``btrfs-remote-backup status`` reads
it directly.  The cache is only a display aid: failing to read or write it
never fails the operation that produced it.

The cache remembers which destination it describes as a hash of
``describe()``, so values of a previous destination are not shown for a new
one, and the file (readable by everyone, like the history) does not reveal the
host or path.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ..i18n import _
from .transfer import format_bytes

log = logging.getLogger(__name__)

SPACE_CACHE_NAME = "destination-space.json"


@dataclass(frozen=True)
class DestinationSpace:
    """Size, used and available bytes of the backup filesystem (``btrfs filesystem usage``)."""

    size: int
    used: int
    avail: int
    checked: datetime

    def as_dict(self) -> dict[str, str]:
        """The ``GetStatus`` fields (all strings, "" when unknown)."""
        return {
            "space_size": str(self.size),
            "space_used": str(self.used),
            "space_avail": str(self.avail),
            "space_checked": self.checked.isoformat(),
        }


EMPTY_SPACE_FIELDS = {"space_size": "", "space_used": "", "space_avail": "", "space_checked": ""}


def parse_space_fields(fields: Sequence[str], checked: datetime) -> DestinationSpace | None:
    """Decode the fields of a ``SPACE`` frame; None when they are malformed."""
    if len(fields) < 3:
        return None
    try:
        size, used, avail = (int(value) for value in fields[:3])
    except ValueError:
        return None
    if min(size, used, avail) < 0:
        return None
    return DestinationSpace(size=size, used=used, avail=avail, checked=checked)


def parse_filesystem_usage(text: str) -> tuple[int, int, int] | None:
    """``(size, used, avail)`` from ``btrfs filesystem usage -b`` output.

    Only the ``Overall:`` block is read: the first ``Device size``, ``Used``
    and ``Free (estimated)`` lines (the per-profile lines are keyed
    ``Data,single`` etc.).  ``Free (estimated)`` carries a ``(min: …)`` suffix.
    The remote receiver parses the same three keys in awk.
    """
    wanted = {"Device size": "size", "Used": "used", "Free (estimated)": "avail"}
    found: dict[str, int] = {}
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        name = wanted.get(key.strip())
        if not sep or name is None or name in found:
            continue
        first = value.split()
        try:
            found[name] = int(first[0]) if first else -1
        except ValueError:
            return None
    if len(found) != 3 or min(found.values()) < 0:
        return None
    return found["size"], found["used"], found["avail"]


def space_from_status(status: dict[str, str]) -> DestinationSpace | None:
    """The inverse of :meth:`DestinationSpace.as_dict`; None when unknown."""
    try:
        checked = datetime.fromisoformat(status.get("space_checked", ""))
    except ValueError:
        return None
    return parse_space_fields(
        [status.get("space_size", ""), status.get("space_used", ""),
         status.get("space_avail", "")],
        checked,
    )


def destination_key(description: str) -> str:
    return hashlib.sha256(description.encode("utf-8")).hexdigest()


def space_cache_path(state_path: Path) -> Path | None:
    """Where the cache lives: beside the state database."""
    if str(state_path) == ":memory:":
        return None
    return state_path.with_name(SPACE_CACHE_NAME)


def save_space(path: Path, destination: str, space: DestinationSpace) -> None:
    """Write the cache atomically; logged and ignored on failure."""
    payload = {
        "destination": destination_key(destination),
        "size": space.size,
        "used": space.used,
        "avail": space.avail,
        "checked": space.checked.isoformat(),
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
            os.chmod(tmp, 0o644)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    except OSError as exc:
        # E.g. the CLI run without root: the next daemon action caches it.
        log.debug("could not cache destination space in %s: %s", path, exc)


def load_space(path: Path, destination: str) -> DestinationSpace | None:
    """The cached figures for ``destination``; None if absent or for another."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("destination") != destination_key(destination):
            return None
        checked = datetime.fromisoformat(payload["checked"])
        return parse_space_fields(
            [str(payload["size"]), str(payload["used"]), str(payload["avail"])], checked
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def format_space(space: DestinationSpace) -> str:
    """'Size 1.8 TB, used 1.2 TB (66%), available 600 GB'."""
    percent = round(100 * space.used / space.size) if space.size else 0
    return _("Size {size}, used {used} ({percent}%), available {avail}").format(
        size=format_bytes(space.size),
        used=format_bytes(space.used),
        percent=percent,
        avail=format_bytes(space.avail),
    )
