"""Incremental-send parent resolution.

The original script picked the newest remote snapshot by *name* and hoped a
directory with the same name existed locally.  That silently falls back to a
full send (or worse, fails mid-transfer) whenever a snapshot was recreated,
restored or renamed.

Here we match on UUID: a local snapshot's identity must equal the destination
snapshot's ``received_uuid``.  The identity is the snapshot's own ``uuid``, or
its ``received_uuid`` when it was itself received, i.e. brought back from the
destination after a restore.  That is exactly the relation ``btrfs send -p``
requires, so a match found here is guaranteed usable.
"""

from __future__ import annotations

from dataclasses import dataclass

from .snapshots import Snapshot, sort_newest_first


@dataclass(frozen=True)
class ParentMatch:
    local: Snapshot
    remote: Snapshot

    @property
    def uuid(self) -> str:
        return self.local.uuid or ""


def resolve_parent(
    local_snapshots: list[Snapshot],
    remote_snapshots: list[Snapshot],
) -> ParentMatch | None:
    """Return the newest snapshot present, by UUID, on both sides."""
    remote_by_uuid = {
        snapshot.uuid: snapshot for snapshot in remote_snapshots if snapshot.uuid
    }
    if not remote_by_uuid:
        return None
    for local in sort_newest_first(local_snapshots):
        if not local.uuid:
            continue
        remote = remote_by_uuid.get(local.uuid)
        if remote is not None:
            return ParentMatch(local=local, remote=remote)
    return None


def explain_no_parent(
    local_snapshots: list[Snapshot],
    remote_snapshots: list[Snapshot],
) -> str:
    """Human-readable reason why no parent could be used."""
    if not remote_snapshots:
        return "the destination holds no snapshots for this source yet"
    if not local_snapshots:
        return (
            "no local snapshots remain; the local parent was deleted or the "
            "snapshot directory was cleared"
        )
    if not any(s.uuid for s in remote_snapshots):
        return (
            "destination snapshots have no received_uuid, so they cannot be "
            "used as incremental parents (were they copied instead of received?)"
        )
    return (
        "no local snapshot's UUID matches a destination received_uuid; the two "
        "sides have diverged"
    )
