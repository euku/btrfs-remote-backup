"""S2: what the real remote setup leaves on the backup host."""

from __future__ import annotations

import os
import pwd
import stat
from pathlib import Path

import pytest
from remote_deploy import BACKUP_USER, RECEIVER, RECEIVER_CONF, RETENTION
from systemtest_lib import run

pytestmark = pytest.mark.systemtest

FORCED_COMMAND = f'command="/usr/bin/sudo -n {RECEIVER} --stdio"'


def owner_and_mode(path: Path) -> tuple[str, str, int]:
    st = path.lstat()
    import grp

    return (pwd.getpwuid(st.st_uid).pw_name, grp.getgrgid(st.st_gid).gr_name,
            stat.S_IMODE(st.st_mode))


def test_setup_remote_creates_deployment(deployed_remote):
    account = pwd.getpwnam(BACKUP_USER)
    group = run(["id", "-gn", BACKUP_USER]).stdout.strip()
    # The account's password is locked: only the forced key gets in.
    assert run(["passwd", "--status", BACKUP_USER]).stdout.split()[1] == "L"

    home = Path(account.pw_dir)
    assert owner_and_mode(home / ".ssh") == ("root", group, 0o750)
    keys = home / ".ssh" / "authorized_keys"
    assert owner_and_mode(keys) == ("root", group, 0o640)
    [entry] = [line for line in keys.read_text().splitlines() if line.strip()]
    options = entry.split(" ssh-ed25519 ")[0]
    assert options.startswith(FORCED_COMMAND)
    for option in ("no-port-forwarding", "no-agent-forwarding", "no-X11-forwarding",
                   "no-pty", "no-user-rc"):
        assert option in options.split(","), options
    public = Path(f"{deployed_remote.key}.pub").read_text().split()[1]
    assert public in entry

    sudoers = Path("/etc/sudoers.d/btrfs-remote-backup")
    assert owner_and_mode(sudoers) == ("root", "root", 0o440)
    assert sudoers.read_text() == (
        f'Defaults!{RECEIVER} env_keep += "SSH_ORIGINAL_COMMAND"\n'
        f"{BACKUP_USER} ALL=(root) NOPASSWD: {RECEIVER} --stdio\n"
    )
    run(["visudo", "-cf", sudoers])

    assert owner_and_mode(RECEIVER) == ("root", "root", 0o755)
    assert owner_and_mode(RECEIVER_CONF) == ("root", "root", 0o644)
    conf = dict(
        line.split("=", 1) for line in RECEIVER_CONF.read_text().splitlines() if "=" in line
    )
    assert conf["root"] == str(deployed_remote.root)
    retention = Path(conf["retention_file"]).read_text()
    for key, value in RETENTION.items():
        assert f"{key}={value}\n" in retention

    # The backup data: root only, the account cannot even traverse it.
    assert owner_and_mode(deployed_remote.root) == ("root", "root", 0o700)
    probe = run(["runuser", "-u", BACKUP_USER, "--", "ls", deployed_remote.root], check=False)
    assert probe.returncode != 0

    assert run(["systemctl", "is-enabled", "btrfs-remote-backup-prune.timer"]).stdout.strip() \
        == "enabled"
    assert run(["systemctl", "is-active", "btrfs-remote-backup-prune.timer"]).stdout.strip() \
        == "active"

    # The host key was pinned and the guided setup's own end-to-end check passed.
    assert "localhost" in deployed_remote.known_hosts.read_text()
    assert any("check after setup: OK" in m for m in deployed_remote.setup_messages)


def test_backup_account_cannot_run_anything_else_with_sudo(deployed_remote):
    del deployed_remote
    for argv in (["/bin/sh", "-c", "id"], [str(RECEIVER), "--prune"], [str(RECEIVER)],
                 ["btrfs", "subvolume", "list", "/"]):
        result = run(["runuser", "-u", BACKUP_USER, "--", "sudo", "-n", *argv], check=False)
        assert result.returncode != 0, argv
        assert "uid=0" not in result.stdout


def test_local_prune_timer_service_runs(deployed_remote):
    del deployed_remote
    run(["systemctl", "start", "btrfs-remote-backup-prune.service"], timeout=300)
    state = run(["systemctl", "show", "-P", "Result", "btrfs-remote-backup-prune.service"])
    assert state.stdout.strip() == "success"
    assert os.path.exists(RECEIVER)
