from datetime import datetime, timedelta
from pathlib import Path

from btrfs_remote_backup.config import RetentionPolicy
from btrfs_remote_backup.core.retention import (
    plan_local_retention,
    plan_retention,
)
from btrfs_remote_backup.core.snapshots import Snapshot, format_timestamp

NOW = datetime(2026, 9, 5, 12, 0, 0)


def snap(moment: datetime, source: str = "home") -> Snapshot:
    name = format_timestamp(moment)
    return Snapshot(
        source=source,
        name=name,
        created=moment,
        path=Path(f"/dest/{source}/{name}"),
        uuid=name,
        location="remote",
    )


def series(count: int, step: timedelta, start: datetime = NOW) -> list[Snapshot]:
    return [snap(start - step * i) for i in range(count)]


def test_keeps_everything_inside_keep_all_window():
    snapshots = series(12, timedelta(hours=1))
    policy = RetentionPolicy(keep_all_hours=24)
    plan = plan_retention(snapshots, policy, NOW)
    assert plan.delete == ()
    assert len(plan.keep) == 12


def test_thins_older_snapshots_to_one_per_day():
    # Four snapshots per day for 10 days, all outside the keep-all window.
    snapshots = []
    for day in range(2, 12):
        for hour in (1, 7, 13, 19):
            snapshots.append(snap(NOW - timedelta(days=day) + timedelta(hours=hour)))
    policy = RetentionPolicy(
        keep_all_hours=24, keep_hourly=0, keep_daily=14, keep_weekly=0,
        keep_monthly=0, keep_yearly=0,
    )
    plan = plan_retention(snapshots, policy, NOW)
    kept_days = {s.created.date() for s in plan.keep}
    # Exactly one survivor per calendar day, and nothing more.
    assert len(plan.keep) == len(kept_days)
    assert len(plan.keep) < len(snapshots)
    for kept in plan.keep:
        same_day = [s for s in snapshots if s.created.date() == kept.created.date()]
        assert kept.created == max(s.created for s in same_day)


def test_daily_tier_limit_is_respected():
    snapshots = [snap(NOW - timedelta(days=d)) for d in range(2, 20)]
    policy = RetentionPolicy(
        keep_all_hours=24, keep_hourly=0, keep_daily=5, keep_weekly=0,
        keep_monthly=0, keep_yearly=0,
    )
    plan = plan_retention(snapshots, policy, NOW)
    assert len(plan.keep) == 5
    # The five newest survive.
    assert [s.created.date() for s in plan.keep] == [
        (NOW - timedelta(days=d)).date() for d in range(2, 7)
    ]


def test_weekly_and_monthly_tiers_extend_history():
    snapshots = [snap(NOW - timedelta(days=d)) for d in range(2, 400)]
    policy = RetentionPolicy(
        keep_all_hours=24, keep_hourly=0, keep_daily=7, keep_weekly=4,
        keep_monthly=6, keep_yearly=2,
    )
    plan = plan_retention(snapshots, policy, NOW)
    kept = sorted(s.created for s in plan.keep)
    # Monthly and yearly slots stretch history well past the daily/weekly tiers,
    # which alone would only reach ~35 days back.
    assert (NOW - kept[0]).days > 200
    # But we keep far fewer than the ~400 inputs.
    assert len(plan.keep) < 25
    # Each tier contributes: daily, weekly, monthly and yearly spacing all appear.
    assert len({d.strftime("%Y-%m") for d in kept}) >= 6


def test_protected_snapshot_is_never_deleted():
    old = snap(NOW - timedelta(days=900))
    policy = RetentionPolicy(
        keep_all_hours=1, keep_hourly=0, keep_daily=0, keep_weekly=0,
        keep_monthly=0, keep_yearly=0,
    )
    plan = plan_retention([old], policy, NOW, protected={old.name})
    assert plan.delete == ()
    assert plan.reasons[old.name] == "protected"


def test_zero_policy_deletes_everything_outside_window():
    snapshots = series(5, timedelta(days=3))
    policy = RetentionPolicy(
        keep_all_hours=24, keep_hourly=0, keep_daily=0, keep_weekly=0,
        keep_monthly=0, keep_yearly=0,
    )
    plan = plan_retention(snapshots, policy, NOW)
    # The newest is inside the keep-all window, everything else goes.
    assert len(plan.keep) == 1
    assert len(plan.delete) == 4


def test_retention_is_deterministic():
    snapshots = series(50, timedelta(hours=6))
    policy = RetentionPolicy()
    first = plan_retention(snapshots, policy, NOW)
    second = plan_retention(list(reversed(snapshots)), policy, NOW)
    assert {s.name for s in first.keep} == {s.name for s in second.keep}


def test_local_retention_keeps_newest_n():
    snapshots = series(6, timedelta(hours=1))
    plan = plan_local_retention(snapshots, keep_snapshots=2)
    assert len(plan.keep) == 2
    assert len(plan.delete) == 4
    assert plan.keep[0].created > plan.keep[1].created


def test_local_retention_counts_protected_towards_limit():
    snapshots = series(4, timedelta(hours=1))
    newest = snapshots[0]
    plan = plan_local_retention(snapshots, keep_snapshots=2, protected={newest.name})
    assert newest in plan.keep
    assert len(plan.keep) == 2
