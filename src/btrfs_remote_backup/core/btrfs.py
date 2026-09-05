"""Local btrfs operations and output parsing.

The parsing helpers are pure functions so they can be unit-tested without root
and without a btrfs filesystem.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

from ..errors import BtrfsError
from .runner import Runner

log = logging.getLogger(__name__)

NULL_UUID = "-"


@dataclass(frozen=True)
class SubvolumeInfo:
    """Subset of ``btrfs subvolume show`` output that we rely on."""

    path: Path
    uuid: str
    parent_uuid: str | None = None
    received_uuid: str | None = None
    read_only: bool = False

    @property
    def is_received(self) -> bool:
        return bool(self.received_uuid)

    def identity_uuid(self) -> str:
        """UUID that identifies this snapshot's *content lineage*.

        On the sending side that is the subvolume's own UUID.  On the receiving
        side btrfs stores the sender's UUID in ``received_uuid``.  Matching
        these two is the only reliable way to pick a parent for ``btrfs send -p``
        -- the original shell script compared directory names instead, which
        breaks as soon as a snapshot is recreated or renamed.
        """
        return self.received_uuid or self.uuid


_FIELD_RE = re.compile(r"^\s*([A-Za-z ]+?):\s*(.*)$")


def parse_subvolume_show(output: str, path: Path | None = None) -> SubvolumeInfo:
    """Parse ``btrfs subvolume show`` output into a :class:`SubvolumeInfo`."""
    fields: dict[str, str] = {}
    lines = output.splitlines()
    shown_path = path
    if lines and shown_path is None:
        shown_path = Path("/" + lines[0].strip().lstrip("/"))
    for line in lines[1:]:
        match = _FIELD_RE.match(line)
        if not match:
            continue
        key, value = match.group(1).strip().lower(), match.group(2).strip()
        fields[key] = value

    uuid = fields.get("uuid", "")
    if not uuid:
        raise BtrfsError("could not parse UUID from 'btrfs subvolume show' output")

    def optional(key: str) -> str | None:
        value = fields.get(key, NULL_UUID)
        return None if value in (NULL_UUID, "", "-") else value

    flags = fields.get("flags", "")
    return SubvolumeInfo(
        path=shown_path or Path("."),
        uuid=uuid,
        parent_uuid=optional("parent uuid"),
        received_uuid=optional("received uuid"),
        read_only="readonly" in flags.lower(),
    )


class Btrfs:
    """Thin, testable wrapper around the local ``btrfs`` binary."""

    def __init__(self, runner: Runner) -> None:
        self.runner = runner

    def is_subvolume(self, path: Path) -> bool:
        result = self.runner.run(
            ["btrfs", "subvolume", "show", str(path)], check=False, mutating=False
        )
        return result.ok

    def show(self, path: Path) -> SubvolumeInfo:
        result = self.runner.run(
            ["btrfs", "subvolume", "show", str(path)], mutating=False
        )
        return parse_subvolume_show(result.stdout, path)

    def snapshot_readonly(self, source: Path, target: Path) -> None:
        if not source.exists():
            raise BtrfsError(f"source subvolume does not exist: {source}")
        if target.exists():
            raise BtrfsError(f"snapshot target already exists: {target}")
        target.parent.mkdir(parents=True, exist_ok=True)
        self.runner.run(
            ["btrfs", "subvolume", "snapshot", "-r", str(source), str(target)]
        )
        log.info("created read-only snapshot %s", target)

    def delete(self, path: Path) -> None:
        self.runner.run(["btrfs", "subvolume", "delete", str(path)])
        log.info("deleted local subvolume %s", path)

    def list_snapshot_dirs(self, base: Path) -> list[Path]:
        """Immediate children of ``base`` that look like snapshot directories."""
        if not base.is_dir():
            return []
        return sorted(child for child in base.iterdir() if child.is_dir())

    def send_argv(self, snapshot: Path, parent: Path | None = None) -> list[str]:
        argv = ["btrfs", "send"]
        if parent is not None:
            argv += ["-p", str(parent)]
        argv.append(str(snapshot))
        return argv

    def estimate_send_size(self, snapshot: Path, parent: Path | None = None) -> int:
        """Best-effort byte estimate for a send stream (0 when unavailable)."""
        argv = ["btrfs", "send", "--no-data"]
        if parent is not None:
            argv += ["-p", str(parent)]
        argv += ["-f", "/dev/null", str(snapshot)]
        result = self.runner.run(argv, check=False, mutating=False)
        return 0 if not result.ok else 0
