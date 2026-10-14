"""S1: killing a stage of the real send/receive pipeline rolls the run back.

A bandwidth limit (pv) keeps the transfer running long enough to kill
``btrfs send`` or ``btrfs receive`` with SIGKILL mid-stream.
"""

from __future__ import annotations

import os
import signal
import threading
import time

import pytest
from systemtest_lib import find_processes, wait_for, write_random

pytestmark = pytest.mark.systemtest

SLOW = {"destination": {"bandwidth_limit_kbps": 2048}}


def run_in_background(env, **overrides):
    env.clock.advance(hours=1)
    manager = env.manager(**overrides)
    outcome: dict[str, list] = {}
    thread = threading.Thread(
        target=lambda: outcome.setdefault("results", manager.run_sync()), daemon=True
    )
    thread.start()
    return thread, outcome


def kill_stage(*argv_prefix: str, exclude: str = "--no-data") -> int:
    """SIGKILL the pipeline stage once it has been streaming for a moment."""

    def stage():
        pids = [
            pid for pid in find_processes(*argv_prefix)
            if exclude not in open(f"/proc/{pid}/cmdline", "rb").read().decode(errors="replace")
        ]
        return pids[0] if pids else None

    pid = wait_for(stage, timeout=60, what=" ".join(argv_prefix))
    time.sleep(2)  # let some data flow, so the receiver holds a partial subvolume
    os.kill(pid, signal.SIGKILL)
    return pid


def finish(thread, outcome):
    thread.join(timeout=120)
    assert not thread.is_alive(), "the job did not finish after its stage was killed"
    [result] = outcome["results"]
    return result


def assert_rolled_back(env, result) -> None:
    assert result.status == "failed", result
    assert env.dest_names() == []
    assert env.incoming() == []
    assert env.local_names() == []
    [record] = env.runs()
    assert record.status == "failed"
    assert record.message == result.message


@pytest.fixture
def big_env(local_env):
    write_random(local_env.live / "data" / "big.bin", 48 * 1024 * 1024)
    return local_env


def test_killed_send_rolls_back(big_env):
    thread, outcome = run_in_background(big_env, **SLOW)
    kill_stage("btrfs", "send")
    result = finish(thread, outcome)
    assert_rolled_back(big_env, result)
    # Recorded as the send stage: the receiver only saw a truncated stream
    # ("short read"), which must not be reported as the cause.
    assert result.message.startswith("btrfs send exited -9"), result.message


def test_killed_receive_rolls_back(big_env):
    thread, outcome = run_in_background(big_env, **SLOW)
    kill_stage("btrfs", "receive")
    result = finish(thread, outcome)
    assert_rolled_back(big_env, result)
    assert result.message.startswith("btrfs receive exited -9"), result.message


def test_retry_after_killed_send_is_clean(big_env):
    thread, outcome = run_in_background(big_env, **SLOW)
    kill_stage("btrfs", "send")
    assert finish(thread, outcome).status == "failed"
    # The next run starts from a clean slate: full send, nothing duplicated.
    result = big_env.backup()
    assert result.ok, result.message
    assert big_env.dest_names() == [result.snapshot_name]
    assert big_env.incoming() == []
