"""S3: the installed, hardened daemon on the real system bus."""

from __future__ import annotations

import ctypes
import os
import socket
import time
from pathlib import Path

import pytest
from service_lib import (
    AUDIT_MESSAGE_ID,
    CONFIG,
    DAEMON,
    TIMER,
    call,
    daemon_reachable,
    journal,
    restart_daemon,
    runs,
    status,
    unit_property,
    wait_for_runs,
)
from systemtest_lib import run, tree_digest, wait_for, write_random

pytestmark = pytest.mark.systemtest

UNITS = [
    "/etc/systemd/system/btrfs-remote-backup-daemon.service",
    "/etc/systemd/system/btrfs-remote-backup.service",
    "/etc/systemd/system/btrfs-remote-backup.timer",
]


def test_units_verify():
    result = run(["systemd-analyze", "verify", *UNITS], check=False)
    ours = [line for line in (result.stdout + result.stderr).splitlines()
            if "btrfs-remote-backup" in line]
    assert result.returncode == 0 and not ours, result.stdout + result.stderr


def test_install_sh_installed_everything():
    for path in [
        *UNITS,
        "/etc/dbus-1/system.d/io.github.euku.BtrfsRemoteBackup1.conf",
        "/usr/share/polkit-1/actions/io.github.euku.btrfsremotebackup.policy",
        "/usr/share/applications/io.github.euku.BtrfsRemoteBackup.desktop",
        "/etc/xdg/autostart/io.github.euku.BtrfsRemoteBackup.desktop",
        "/usr/share/knotifications6/btrfs-remote-backup.notifyrc",
        "/usr/share/kio/servicemenus/btrfs-remote-backup-restore.desktop",
        "/usr/share/locale/de/LC_MESSAGES/btrfs-remote-backup.mo",
        "/usr/share/btrfs-remote-backup/btrfs-remote-backup-helper",
        "/usr/share/btrfs-remote-backup/setup-remote.sh",
        "/usr/share/btrfs-remote-backup/uninstall-remote.sh",
    ]:
        assert Path(path).is_file(), path
    actions = run(["pkaction"]).stdout.split()
    for action in ("backup-now", "restore", "configure"):
        assert f"io.github.euku.btrfsremotebackup.{action}" in actions
    exec_start = unit_property(DAEMON, "ExecStart")
    binary = exec_start.split("path=", 1)[1].split()[0].rstrip(";")
    assert os.access(binary, os.X_OK), exec_start


def assert_space_reported(data: dict[str, str]) -> None:
    size, used, avail = (int(data[key]) for key in ("space_size", "space_used", "space_avail"))
    assert size > 0 and 0 < used <= size and 0 < avail <= size, data
    assert data["space_checked"], data


def test_daemon_starts_under_hardening(daemon_env):
    assert unit_property(DAEMON, "ProtectSystem") == "strict"
    # /home is opened by ReadWritePaths= for file restores (see the unit).
    assert unit_property(DAEMON, "ProtectHome") == "no"
    assert "/home" in unit_property(DAEMON, "ReadWritePaths")
    assert "/run/user" in unit_property(DAEMON, "ReadOnlyPaths")
    assert unit_property(DAEMON, "SystemCallFilter")  # resolved to a syscall allow-list
    assert unit_property(DAEMON, "NoNewPrivileges") == "yes"
    daemon_env.start(retention={"local": {"keep_snapshots": 1}})
    assert call("StartBackup", "asb", 0, "false").data is True
    [first] = wait_for_runs(1)
    assert first["status"] == "success", first
    (daemon_env.live / "docs" / "next.txt").write_text("second run\n")
    time.sleep(1.1)  # snapshot names have one-second resolution
    assert call("StartBackup", "asb", 0, "false").data is True
    history = wait_for_runs(2)
    second = history[-1]
    assert second["status"] == "success", second
    assert second["strategy"] == "incremental"
    # Snapshot, send, receive, finalize and local prune all worked as the
    # hardened service: only the newest local snapshot is left.
    assert daemon_env.local_names() == [second["snapshot"]]
    assert daemon_env.dest_names() == sorted([first["snapshot"], second["snapshot"]])
    assert tree_digest(daemon_env.dest_dir / second["snapshot"]) == tree_digest(daemon_env.live)
    # `btrfs filesystem usage` of the destination works inside the sandbox.
    assert_space_reported(status())


def test_daemon_backs_up_over_ssh_under_hardening(daemon_env, deployed_remote):
    destination = deployed_remote.destination(compression="auto")
    daemon_env.destination = destination
    daemon_env.dest_root = deployed_remote.root
    daemon_env.name = "hardened-ssh"
    daemon_env.start(source=[{"subvolume": str(daemon_env.live), "name": "hardened-ssh"}])
    assert call("StartBackup", "asb", 0, "false").data is True
    [record] = wait_for_runs(1)
    assert record["status"] == "success", record
    assert (deployed_remote.root / "hardened-ssh" / record["snapshot"]).is_dir()
    # The receiver's SPACE frames reached the cache the daemon reports.
    assert_space_reported(status())


def test_config_changes_work_under_hardening(daemon_env):
    # SetRetention and SetSchedule write /etc as the hardened daemon.
    daemon_env.start()
    result = call("SetRetention", "iiiiiii", 5, 6, 7, 8, 9, 10, 3)
    assert result.ok and result.data is True, result.error
    assert "keep_daily = 7" in CONFIG.read_text()
    result = call("SetSchedule", "ss", "custom", "*-*-* 03:00:00")
    assert result.ok and result.data is True, result.error
    assert 'mode = "custom"' in CONFIG.read_text()
    dropin = Path("/etc/systemd/system/btrfs-remote-backup.timer.d/override.conf")
    assert "OnCalendar=*-*-* 03:00:00" in dropin.read_text()
    # Started with --no-block, so the daemon does not wait for it.
    wait_for(lambda: unit_property(TIMER, "ActiveState") == "active", timeout=30,
             what="the timer to start")


def test_daemon_start_applies_the_schedule(daemon_env):
    # Regression: only SetSchedule ever enabled the timer, so a configured
    # machine never ran an automatic backup.  This is also the only proof
    # that the hardened daemon can enable and disable the timer itself.
    dropin = Path("/etc/systemd/system/btrfs-remote-backup.timer.d/override.conf")
    run(["systemctl", "disable", "--now", TIMER])
    daemon_env.start(schedule={"mode": "daily"})
    assert "OnCalendar=daily" in dropin.read_text()
    assert unit_property(TIMER, "UnitFileState") == "enabled"
    wait_for(lambda: unit_property(TIMER, "ActiveState") == "active", timeout=30,
             what="the timer to start")
    assert status()["schedule_error"] == ""

    daemon_env.start()  # mode = "manual"
    assert unit_property(TIMER, "UnitFileState") == "disabled"
    wait_for(lambda: unit_property(TIMER, "ActiveState") == "inactive", timeout=30,
             what="the timer to stop")


def test_first_configuration_enables_the_timer(daemon_env):
    run(["systemctl", "disable", "--now", TIMER])
    CONFIG.unlink()
    run(["systemctl", "restart", DAEMON], check=False)
    wait_for(daemon_reachable, timeout=30, what="the daemon on the bus")
    assert unit_property(TIMER, "UnitFileState") == "disabled"  # placeholder: untouched
    daemon_env.write_config(schedule={"mode": "hourly"})
    status()  # clients make the daemon adopt the new file
    wait_for(lambda: unit_property(TIMER, "UnitFileState") == "enabled", timeout=60,
             what="the daemon to enable the timer after setup")


def test_unconfigured_daemon_takes_no_snapshot(daemon_env):
    # With the example configuration install.sh ships, the daemon starts but
    # takes no snapshot on its own, and reports the unreachable destination.
    run(["install", "-m", "0640", "data/config/config.example.toml", CONFIG])
    restart_daemon()
    def checked():
        current = status()
        return current if current.get("destination_check") not in ("", "pending") else None

    current = wait_for(checked, timeout=60, what="the destination check")
    assert current["state"] == "idle", current
    assert current["destination_check"] == "failed", current
    assert not Path("/mnt/btrfs_snapshots").exists()
    assert runs() == []


def test_unconfigured_daemon_reports_setup_required(daemon_env):
    del daemon_env
    CONFIG.unlink()
    run(["systemctl", "restart", DAEMON], check=False)
    wait_for(daemon_reachable, timeout=30, what="the daemon on the bus")
    assert status()["state"] == "setup-required"
    assert runs() == []


def test_dbus_methods_reachable_for_unprivileged_users(daemon_env):
    daemon_env.start()
    result = call("GetStatus", user="bob")
    assert result.ok, result.error
    assert result.data["state"] == "idle"
    assert call("ListRuns", "i", 5, user="bob").ok


def test_cancel_during_transfer(daemon_env):
    write_random(daemon_env.live / "data" / "big.bin", 64 * 1024 * 1024)
    daemon_env.start(destination={**daemon_env.destination, "bandwidth_limit_kbps": 2048})
    assert call("StartBackup", "asb", 0, "false").data is True
    wait_for(lambda: status().get("stage") == "transfer", timeout=60, what="the transfer")
    assert call("CancelBackup").data is True
    [record] = wait_for_runs(1)
    assert record["status"] == "cancelled", record
    assert daemon_env.local_names() == []
    assert daemon_env.dest_names() == []
    assert daemon_env.incoming() == []


def _shutdown_bus_connection(pid: int) -> int:
    """Close the daemon's system-bus socket from outside (pidfd_getfd)."""
    libc = ctypes.CDLL(None, use_errno=True)
    pidfd = os.pidfd_open(pid)
    closed = 0
    try:
        for entry in Path(f"/proc/{pid}/fd").iterdir():
            try:
                link = os.readlink(entry)
            except FileNotFoundError:
                # The daemon keeps running during the scan, and exits once its
                # bus socket is shut down: its descriptors can go away any time.
                continue
            if not link.startswith("socket:"):
                continue
            fd = libc.syscall(438, pidfd, int(entry.name), 0)  # pidfd_getfd
            if fd < 0:
                continue
            sock = socket.socket(fileno=fd)
            try:
                if sock.family == socket.AF_UNIX and \
                        sock.getpeername() == "/run/dbus/system_bus_socket":
                    sock.shutdown(socket.SHUT_RDWR)
                    closed += 1
            except OSError:
                pass
            finally:
                sock.close()
    finally:
        os.close(pidfd)
    return closed


def test_bus_loss_restarts_daemon(daemon_env):
    daemon_env.start()
    pid = int(unit_property(DAEMON, "MainPID"))
    restarts = int(unit_property(DAEMON, "NRestarts"))
    assert _shutdown_bus_connection(pid) == 1
    # It must exit non-zero (not linger off the bus) so systemd restarts it.
    wait_for(lambda: int(unit_property(DAEMON, "NRestarts")) > restarts, timeout=60,
             what="systemd to restart the daemon")
    wait_for(daemon_reachable, timeout=60, what="the daemon back on the bus")
    assert int(unit_property(DAEMON, "MainPID")) != pid
    messages = " ".join(e.get("MESSAGE", "") for e in journal("-u", DAEMON, "-b"))
    assert "lost the D-Bus connection" in messages


def test_journal_identifiers(daemon_env):
    daemon_env.start()
    cursor = run(["journalctl", "-n", "0", "--show-cursor", "-q"]).stdout.split("cursor: ")[-1]
    cursor = cursor.strip()
    result = run(["btrfs-remote-backup", "backup"], check=False, timeout=300)
    assert result.returncode == 0, result.stdout + result.stderr
    entries = journal(f"--after-cursor={cursor}")
    identifiers = {e.get("SYSLOG_IDENTIFIER") for e in entries}
    assert "btrfs-remote-backup" in identifiers  # the CLI
    assert "btrfs-remote-backup-daemon" in identifiers
    actions = [e for e in entries if e.get("MESSAGE_ID") == AUDIT_MESSAGE_ID]
    assert any(e.get("BRB_ACTION") == "start-backup" and e.get("BRB_OUTCOME") == "ok"
               for e in actions), actions
    assert all(e.get("BRB_ACTOR") for e in actions)
