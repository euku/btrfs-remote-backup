"""Snapshot naming and the snapshot record type."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

TIMESTAMP_FORMAT = "%Y-%m-%d_%H-%M-%S"
TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}$")


def format_timestamp(moment: datetime) -> str:
    return moment.strftime(TIMESTAMP_FORMAT)


def parse_timestamp(name: str) -> datetime | None:
    """Parse a snapshot directory name, returning ``None`` if it is not one."""
    if not TIMESTAMP_RE.match(name):
        return None
    try:
        return datetime.strptime(name, TIMESTAMP_FORMAT)
    except ValueError:
        return None


def is_snapshot_name(name: str) -> bool:
    return parse_timestamp(name) is not None


@dataclass(frozen=True)
class Snapshot:
    """A snapshot on either side of the link.

    ``uuid`` is the local subvolume UUID for local snapshots (the
    ``received_uuid`` for one brought back from the destination) and the
    ``received_uuid`` for remote ones, so that the two can be compared directly
    when resolving an incremental parent.
    """

    source: str
    name: str
    created: datetime
    path: Path
    uuid: str | None = None
    location: str = "local"

    @classmethod
    def from_path(
        cls,
        source: str,
        path: Path,
        *,
        uuid: str | None = None,
        location: str = "local",
    ) -> Snapshot | None:
        created = parse_timestamp(path.name)
        if created is None:
            return None
        return cls(
            source=source,
            name=path.name,
            created=created,
            path=path,
            uuid=uuid,
            location=location,
        )

    def __str__(self) -> str:  # pragma: no cover - display helper
        return f"{self.location}:{self.source}/{self.name}"


def sort_newest_first(snapshots: list[Snapshot]) -> list[Snapshot]:
    return sorted(snapshots, key=lambda s: (s.created, s.name), reverse=True)


def sort_oldest_first(snapshots: list[Snapshot]) -> list[Snapshot]:
    return sorted(snapshots, key=lambda s: (s.created, s.name))
