"""S3: the systemd timer wakes the daemon; it is not a second backup engine."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest
from service_lib import (
    TIMER,
    TRIGGER,
    call,
    journal,
    runs,
    status,
    unit_property,
    wait_for_runs,
)
from systemtest_lib import run, wait_for, write_random

pytestmark = pytest.mark.systemtest

DROPIN = Path("/etc/systemd/system/btrfs-remote-backup.timer.d/zz-systemtest.conf")
STAMP = Path("/var/lib/systemd/timers/stamp-btrfs-remote-backup.timer")


def set_timer(on_calendar: str) -> None:
    DROPIN.parent.mkdir(parents=True, exist_ok=True)
    DROPIN.write_text(
        "[Timer]\nOnCalendar=\n"
        f"OnCalendar={on_calendar}\n"
        "RandomizedDelaySec=0\nAccuracySec=1s\n"
    )
    run(["systemctl", "daemon-reload"])


def test_timer_triggers_backup(daemon_env):
    daemon_env.start()
    set_timer("*:*:0/10")
    run(["systemctl", "start", TIMER])
    [record] = wait_for_runs(1, timeout=120)
    run(["systemctl", "stop", TIMER])
    assert record["status"] == "success", record
    assert daemon_env.dest_names() == [record["snapshot"]]
    # The trigger asked the daemon; it ran nothing itself.
    trigger = journal("-u", TRIGGER, "-b")
    assert any(e.get("SYSLOG_IDENTIFIER") == "btrfs-remote-backup-trigger" for e in trigger) \
        or unit_property(TRIGGER, "Result") == "success"
    assert unit_property(TRIGGER, "ExecMainStatus") == "0"


def test_persistent_catchup(daemon_env):
    daemon_env.start()
    # Persistent= comes from the shipped unit; the test drop-in only moves
    # the calendar.
    assert unit_property(TIMER, "Persistent") == "yes"
    # A daily window that passed a few minutes ago while the timer was not
    # running, and a stamp from yesterday: Persistent=true must catch it up
    # as soon as the timer starts again.
    missed = (datetime.now() - timedelta(minutes=5)).strftime("%H:%M:00")
    set_timer(f"*-*-* {missed}")
    STAMP.parent.mkdir(parents=True, exist_ok=True)
    STAMP.touch()
    run(["touch", "-d", "1 day ago", STAMP])
    run(["systemctl", "start", TIMER])
    [record] = wait_for_runs(1, timeout=120)
    run(["systemctl", "stop", TIMER])
    assert record["status"] == "success", record


def test_trigger_and_manual_share_lock(daemon_env):
    write_random(daemon_env.live / "data" / "big.bin", 48 * 1024 * 1024)
    daemon_env.start(destination={**daemon_env.destination, "bandwidth_limit_kbps": 4096})
    assert call("StartBackup", "asb", 0, "false").data is True
    wait_for(lambda: status()["state"] == "running", timeout=30, what="the manual run")
    # The timer's trigger arrives during the manual run: it must not start a
    # second job (the trigger itself succeeds; the daemon declines).
    run(["systemctl", "start", TRIGGER], timeout=150)
    assert call("StartBackup", "asb", 0, "false").data is False
    history = wait_for_runs(1, timeout=300)
    assert len(history) == 1, history
    assert history[0]["status"] == "success"
    assert len(daemon_env.dest_names()) == 1
    assert len(runs()) == 1


def test_scheduled_run_honors_pause(daemon_env):
    daemon_env.start()
    assert call("Pause", "i", 0).data is True
    run(["systemctl", "start", TRIGGER], timeout=150)
    assert status()["state"] == "paused"
    assert runs() == []
    assert call("Resume").data is True
    run(["systemctl", "start", TRIGGER], timeout=150)
    [record] = wait_for_runs(1)
    assert record["status"] == "success"
