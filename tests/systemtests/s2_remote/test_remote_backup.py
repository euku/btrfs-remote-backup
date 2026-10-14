"""S2: backups through the real forced key, sudo rule and receiver."""

from __future__ import annotations

import logging
import os
import shutil
import signal
import threading
import time
from pathlib import Path

import pytest
from remote_deploy import RECEIVER, ssh_receiver
from systemtest_lib import (
    find_processes,
    received_uuid_of,
    run,
    subvolume_show,
    tree_digest,
    uuid_of,
    wait_for,
    write_random,
)

pytestmark = pytest.mark.systemtest


def change(env, step: int) -> None:
    (env.live / "docs" / f"note-{step}.txt").write_text(f"change {step}\n")


def assert_backed_up(env, result) -> None:
    assert result.ok, result.message
    local = env.local_dir / result.snapshot_name
    final = env.dest_dir / result.snapshot_name
    assert tree_digest(final) == tree_digest(local)
    assert received_uuid_of(final) == uuid_of(local)
    assert env.incoming() == []


def test_backup_over_ssh(remote_env):
    first = remote_env.backup()
    assert first.strategy == "full"
    assert_backed_up(remote_env, first)
    change(remote_env, 1)
    second = remote_env.backup()
    assert second.strategy == "incremental", second.message
    assert second.parent_name == first.snapshot_name
    assert_backed_up(remote_env, second)
    assert remote_env.dest_names() == [first.snapshot_name, second.snapshot_name]


def test_received_uuid_survives_remote_finalize(remote_env):
    result = remote_env.backup()
    assert result.ok, result.message
    final = remote_env.dest_dir / result.snapshot_name
    assert received_uuid_of(final) == uuid_of(remote_env.local_dir / result.snapshot_name)
    assert subvolume_show(final)["flags"] == "readonly"
    assert remote_env.incoming() == []


def test_first_backup_refuses_without_full_send_consent(remote_env):
    result = remote_env.backup(behaviour={"allow_full_send": "ask"})
    assert result.status == "needs-full-send"
    assert remote_env.dest_names() == []
    assert remote_env.local_names() == []
    explicit = remote_env.backup(force_full=True, behaviour={"allow_full_send": "ask"})
    assert explicit.strategy == "full"
    assert_backed_up(remote_env, explicit)


def test_remote_retention_keeps_the_newest_snapshot(remote_env):
    # The strictest policy still keeps the snapshot just sent: it is the
    # parent of the next incremental send (AGENTS.md rule 8).  The receiver
    # applies the policy itself, so this is its behavior, not the client's.
    nothing = {
        "remote": {"keep_all_hours": 0, "keep_hourly": 0, "keep_daily": 0,
                   "keep_weekly": 0, "keep_monthly": 0, "keep_yearly": 0},
        "local": {"keep_snapshots": 1},
    }
    first = remote_env.backup(retention=nothing)
    assert first.ok, first.message
    change(remote_env, 1)
    second = remote_env.backup(retention=nothing)
    assert second.ok, second.message
    assert second.pruned_remote == (first.snapshot_name,)
    assert remote_env.dest_names() == [second.snapshot_name]
    change(remote_env, 2)
    third = remote_env.backup(retention=nothing)
    assert third.strategy == "incremental", third.message
    assert_backed_up(remote_env, third)


def test_remote_retention_follows_the_policy(remote_env):
    policy = {
        "remote": {"keep_all_hours": 2, "keep_hourly": 0, "keep_daily": 0,
                   "keep_weekly": 0, "keep_monthly": 0, "keep_yearly": 0},
    }
    names = []
    for step in range(4):
        change(remote_env, step)
        # Snapshot names lie in the past, as the receiver measures ages with
        # its own clock: runs at -24 h, -23 h, … are all older than 2 h.
        result = remote_env.backup(retention=policy)
        assert result.ok, result.message
        names.append(result.snapshot_name)
    assert remote_env.dest_names() == names[-1:]


@pytest.mark.parametrize("compression", ["zstd", "auto"])
def test_compressed_transfer(remote_env, compression, caplog):
    caplog.set_level(logging.INFO)
    write_random(remote_env.live / "data" / "more.bin", 4 * 1024 * 1024)
    (remote_env.live / "data" / "text.txt").write_text("compressible " * 100_000)
    destination = {"destination": {"compression": compression}}
    first = remote_env.backup(**destination)
    assert_backed_up(remote_env, first)
    change(remote_env, 1)
    second = remote_env.backup(**destination)
    assert second.strategy == "incremental"
    assert_backed_up(remote_env, second)
    assert "zstd -3" in caplog.text


def test_auto_compression_falls_back_visibly_without_receiver_zstd(
    remote_env, deployed_remote, caplog, tmp_path
):
    # Take zstd away from the receiver only: the client keeps a private copy
    # on its own PATH, the receiver (sudo's secure_path) finds none.
    private_bin = tmp_path / "bin"
    private_bin.mkdir()
    zstd = Path("/usr/bin/zstd")
    hidden = Path("/usr/bin/zstd.hidden-by-systemtest")
    shutil.copy2(zstd, private_bin / "zstd")
    old_path = os.environ["PATH"]
    os.environ["PATH"] = f"{private_bin}:{old_path}"
    zstd.rename(hidden)
    try:
        hello = ssh_receiver(deployed_remote, b"BRB/1\tHELLO\n").stdout
        assert b"HELLO\t1\t-\t" in hello, hello
        caplog.set_level(logging.INFO)
        result = remote_env.backup(destination={"compression": "auto"})
        assert_backed_up(remote_env, result)
        assert "receiver does not support zstd compression" in caplog.text
        assert "zstd -3" not in caplog.text
    finally:
        hidden.rename(zstd)
        os.environ["PATH"] = old_path


def test_helper_version_mismatch(remote_env, preserve):
    preserve(RECEIVER)
    text = RECEIVER.read_text()
    old = "\n".join(
        'HELPER_VERSION="1.0.0"' if line.startswith("HELPER_VERSION=") else line
        for line in text.splitlines()
    )
    RECEIVER.write_text(old + "\n")
    result = remote_env.backup()
    assert result.status == "failed"
    assert "too old" in result.message and "setup again" in result.message, result.message
    # Refused in the preflight: no snapshot was taken, nothing was sent.
    assert remote_env.local_names() == []
    assert remote_env.dest_names() == []


def test_changed_host_key_stops_backup(remote_env, tmp_path):
    keys = sorted(Path("/etc/ssh").glob("ssh_host_*"))
    saved = tmp_path / "host-keys"
    saved.mkdir()
    for key in keys:
        (saved / key.name).write_bytes(key.read_bytes())
    try:
        for key in keys:
            key.unlink()
        run(["ssh-keygen", "-A"])
        run(["systemctl", "restart", "ssh"])
        result = remote_env.backup()
        assert result.status == "failed"
        assert "host key" in result.message.lower(), result.message
        assert remote_env.local_names() == []
        assert remote_env.dest_names() == []
    finally:
        for key in Path("/etc/ssh").glob("ssh_host_*"):
            key.unlink()
        for key in keys:
            key.write_bytes((saved / key.name).read_bytes())
            key.chmod(0o600 if not key.name.endswith(".pub") else 0o644)
        run(["systemctl", "restart", "ssh"])
    # With the original key back, backups work again.
    assert remote_env.backup().ok


def test_bandwidth_limit_and_port(remote_env):
    from btrfs_remote_backup.core.remote_provision import pin_host_key

    dropin = Path("/etc/ssh/sshd_config.d/brb-systemtest-port.conf")
    dropin.write_text("Port 22\nPort 2222\n")
    try:
        run(["systemctl", "restart", "ssh"])
        dest = remote_env.destination
        warnings, fingerprint = pin_host_key("localhost", 2222, Path(dest["known_hosts"]))
        assert not warnings and fingerprint
        write_random(remote_env.live / "data" / "paced.bin", 6 * 1024 * 1024)
        started = time.monotonic()
        result = remote_env.backup(destination={"port": 2222, "bandwidth_limit_kbps": 1024})
        elapsed = time.monotonic() - started
        assert_backed_up(remote_env, result)
        # 9+ MiB at 1 MiB/s: the limit really applies.
        assert elapsed > 6, elapsed
    finally:
        dropin.unlink()
        run(["systemctl", "restart", "ssh"])


def test_connection_drop_mid_transfer(remote_env):
    write_random(remote_env.live / "data" / "big.bin", 32 * 1024 * 1024)
    remote_env.clock.advance(hours=1)
    manager = remote_env.manager(destination={"bandwidth_limit_kbps": 2048})
    outcome: dict = {}
    thread = threading.Thread(target=lambda: outcome.setdefault("r", manager.run_sync()))
    thread.start()

    wait_for(lambda: find_processes("pv"), timeout=60, what="pv")
    time.sleep(3)
    pids = find_processes("ssh")
    assert pids, "no ssh session to drop"
    for pid in pids:
        os.kill(pid, signal.SIGKILL)
    thread.join(timeout=180)
    assert not thread.is_alive()
    [failed] = outcome["r"]
    assert failed.status == "failed", failed
    assert remote_env.dest_names() == []
    # The next run's RECOVER clears whatever the dropped receive left behind.
    result = remote_env.backup()
    assert_backed_up(remote_env, result)
    assert remote_env.dest_names() == [result.snapshot_name]


def test_retry_after_lost_response(remote_env, deployed_remote):
    # Send a stream ourselves and ignore the answer, as if the connection
    # dropped right after the receiver finished.  Retrying the same RECEIVE
    # must report ALREADY_COMPLETE and create no duplicate.
    snapshot = remote_env.snapshot_base / remote_env.name / "2026-01-01_00-00-00"
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    run(["btrfs", "subvolume", "snapshot", "-r", remote_env.live, snapshot])
    uuid = uuid_of(snapshot)
    stream = run(["btrfs", "send", snapshot], text=False).stdout
    header = f"BRB/1\tRECEIVE\t{remote_env.name}\t{snapshot.name}\t{uuid}\tnone\n".encode()
    assert ssh_receiver(deployed_remote, b"BRB/1\tPREPARE\t" + remote_env.name.encode() + b"\n")\
        .returncode == 0
    first = ssh_receiver(deployed_remote, header + stream)
    assert first.returncode == 0, first.stderr
    assert b"OK\tRECEIVED" in first.stdout
    retry = ssh_receiver(deployed_remote, header + stream)
    assert retry.returncode == 0, retry.stderr
    assert retry.stdout.startswith(b"BRB/1\tOK\tALREADY_COMPLETE\t" + snapshot.name.encode())
    assert remote_env.dest_names() == [snapshot.name]
    assert remote_env.incoming() == []
    inventory = ssh_receiver(
        deployed_remote, b"BRB/1\tINVENTORY\t" + remote_env.name.encode() + b"\n"
    ).stdout.decode()
    assert inventory.count("\tSNAPSHOT\t") == 1
    assert f"\t{uuid}\n" in inventory
    # And the job takes it as the parent of an incremental send.
    change(remote_env, 1)
    result = remote_env.backup()
    assert result.strategy == "incremental", result.message
    assert result.parent_name == snapshot.name
