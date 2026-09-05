"""Tiered retention.

This module is deliberately pure: it takes a list of snapshots and a policy and
returns which ones to keep and which to delete.  No subprocesses, no clock
access (``now`` is injected), no filesystem -- so it is fully unit-testable.

The original shell script recomputed this by re-parsing directory names with
``sed`` and ``date`` on every run; here the directory name is only ever an
opaque label and all decisions are made on parsed ``datetime`` values.

Policy semantics, newest to oldest:

* every snapshot newer than ``keep_all_hours`` is kept unconditionally;
* then, for each tier (hourly, daily, weekly, monthly, yearly) the newest
  snapshot of each period is kept, for at most ``keep_<tier>`` distinct periods;
* anything not claimed by a tier is deleted.

A snapshot claimed by any tier survives, so the tiers overlap gracefully and
the policy degrades sensibly when a machine is off for a while.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from ..config import RetentionPolicy
from .snapshots import Snapshot, sort_newest_first


@dataclass(frozen=True)
class RetentionPlan:
    keep: tuple[Snapshot, ...]
    delete: tuple[Snapshot, ...]
    reasons: dict[str, str]

    @property
    def is_noop(self) -> bool:
        return not self.delete


def _period_key(moment: datetime, tier: str) -> str:
    if tier == "hourly":
        return moment.strftime("%Y-%m-%d_%H")
    if tier == "daily":
        return moment.strftime("%Y-%m-%d")
    if tier == "weekly":
        iso = moment.isocalendar()
        return f"{iso.year}-W{iso.week:02d}"
    if tier == "monthly":
        return moment.strftime("%Y-%m")
    if tier == "yearly":
        return moment.strftime("%Y")
    raise ValueError(f"unknown retention tier: {tier}")


TIERS = ("hourly", "daily", "weekly", "monthly", "yearly")


def plan_retention(
    snapshots: list[Snapshot],
    policy: RetentionPolicy,
    now: datetime,
    *,
    protected: set[str] | None = None,
) -> RetentionPlan:
    """Decide which snapshots to keep.

    ``protected`` holds snapshot names that must never be deleted regardless of
    policy -- used for the snapshot just created and for the parent needed by
    the next incremental send.
    """
    protected = protected or set()
    ordered = sort_newest_first(list(snapshots))
    keep: list[Snapshot] = []
    delete: list[Snapshot] = []
    reasons: dict[str, str] = {}

    cutoff = now - timedelta(hours=policy.keep_all_hours)
    claimed: dict[str, set[str]] = {tier: set() for tier in TIERS}
    limits = {tier: getattr(policy, f"keep_{tier}") for tier in TIERS}

    for snapshot in ordered:
        if snapshot.name in protected:
            keep.append(snapshot)
            reasons[snapshot.name] = "protected"
            continue

        if policy.keep_all_hours > 0 and snapshot.created >= cutoff:
            keep.append(snapshot)
            reasons[snapshot.name] = f"within keep-all window ({policy.keep_all_hours}h)"
            continue

        claimed_by: str | None = None
        for tier in TIERS:
            limit = limits[tier]
            if limit <= 0:
                continue
            key = _period_key(snapshot.created, tier)
            if key in claimed[tier]:
                continue
            if len(claimed[tier]) >= limit:
                continue
            claimed[tier].add(key)
            if claimed_by is None:
                claimed_by = f"{tier} slot {key}"

        if claimed_by is not None:
            keep.append(snapshot)
            reasons[snapshot.name] = claimed_by
        else:
            delete.append(snapshot)
            reasons[snapshot.name] = "outside all retention tiers"

    return RetentionPlan(tuple(keep), tuple(delete), reasons)


def plan_local_retention(
    snapshots: list[Snapshot],
    keep_snapshots: int,
    *,
    protected: set[str] | None = None,
) -> RetentionPlan:
    """Keep only the newest ``keep_snapshots`` local snapshots.

    Local snapshots exist purely as incremental-send parents, so the policy is a
    simple count rather than a time ladder.
    """
    protected = protected or set()
    ordered = sort_newest_first(list(snapshots))
    keep: list[Snapshot] = []
    delete: list[Snapshot] = []
    reasons: dict[str, str] = {}

    kept_count = 0
    for snapshot in ordered:
        if snapshot.name in protected:
            keep.append(snapshot)
            reasons[snapshot.name] = "protected"
            kept_count += 1
            continue
        if kept_count < keep_snapshots:
            keep.append(snapshot)
            reasons[snapshot.name] = f"newest {keep_snapshots} kept as send parents"
            kept_count += 1
        else:
            delete.append(snapshot)
            reasons[snapshot.name] = "older than local parent window"

    return RetentionPlan(tuple(keep), tuple(delete), reasons)
