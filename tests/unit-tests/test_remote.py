from pathlib import Path

import pytest

from btrfs_remote_backup.config import Destination
from btrfs_remote_backup.core.remote import (
    LocalDestination,
    SshDestination,
    make_destination,
)
from btrfs_remote_backup.errors import RemoteError

SSH_CONFIG = Destination(
    type="ssh",
    host="backup.example.net",
    port=22022,
    user="backup",
    key=Path("/var/lib/btrfs-remote-backup/id_ed25519"),
    path=Path("/mnt/backup-disk/backup"),
)

LOCAL_CONFIG = Destination(type="local", path=Path("/mnt/backup"))


def test_make_destination_dispatch(runner):
    assert isinstance(make_destination(SSH_CONFIG, runner), SshDestination)
    assert isinstance(make_destination(LOCAL_CONFIG, runner), LocalDestination)


def test_ssh_base_includes_key_port_and_batchmode(runner):
    dest = SshDestination(SSH_CONFIG, runner)
    argv = dest.ssh_base()
    assert argv[:3] == ["ssh", "-p", "22022"]
    assert "-i" in argv
    assert "BatchMode=yes" in argv
    assert argv[-1] == "backup@backup.example.net"


def test_privileged_commands_get_sudo(runner):
    dest = SshDestination(SSH_CONFIG, runner)
    dest.exec(["btrfs", "subvolume", "delete", "/mnt/backup-disk/backup/home/x"])
    assert runner.called_with("sudo -n btrfs subvolume delete")


def test_helper_replaces_sudo(runner):
    config = Destination(**{**SSH_CONFIG.__dict__, "helper": "/usr/local/sbin/helper"})
    dest = SshDestination(config, runner)
    dest.exec(["btrfs", "subvolume", "delete", "/mnt/backup-disk/backup/home/x"])
    rendered = runner.rendered_calls()[-1]
    assert "/usr/local/sbin/helper btrfs subvolume delete" in rendered
    assert "sudo" not in rendered


def test_paths_with_spaces_are_quoted_not_split(runner):
    """Regression guard: the shell script interpolated paths unquoted."""
    config = Destination(**{**SSH_CONFIG.__dict__, "path": Path("/mnt/my backup")})
    dest = SshDestination(config, runner)
    dest.ensure_dirs("home")
    remote_arg = runner.calls[-1][-1]
    import shlex

    parsed = shlex.split(remote_arg)
    assert "/mnt/my backup/home" in parsed
    assert "/mnt/my backup/home/transfer" in parsed


def test_injection_attempt_is_not_executed(runner):
    """A path containing shell metacharacters stays a single argument."""
    import shlex

    evil = Path("/mnt/backup/home; rm -rf /")
    dest = SshDestination(SSH_CONFIG, runner)
    dest.exec(["btrfs", "subvolume", "delete", str(evil)])

    # ssh receives exactly one remote-command argument...
    remote_arg = runner.calls[-1][-1]
    # ...and when the remote shell splits it, the evil path is one intact word,
    # so `rm -rf /` is never a command of its own.
    parsed = shlex.split(remote_arg)
    assert parsed == ["sudo", "-n", "btrfs", "subvolume", "delete", str(evil)]
    assert "rm" not in parsed


def test_local_destination_runs_directly(runner):
    dest = LocalDestination(LOCAL_CONFIG, runner)
    dest.exec(["btrfs", "subvolume", "delete", "/mnt/backup/home/x"])
    assert runner.rendered_calls()[-1] == "btrfs subvolume delete /mnt/backup/home/x"
    assert not runner.called_with("ssh")


def test_receive_argv_local_and_remote(runner):
    local = LocalDestination(LOCAL_CONFIG, runner)
    assert local.receive_argv(Path("/mnt/backup/home/transfer")) == [
        "btrfs",
        "receive",
        "/mnt/backup/home/transfer",
    ]
    remote = SshDestination(SSH_CONFIG, runner)
    argv = remote.receive_argv(Path("/mnt/backup-disk/backup/home/transfer"))
    assert argv[0] == "ssh"
    assert "btrfs receive" in argv[-1]


def test_list_snapshot_names_filters_non_snapshots(runner):
    runner.expect("ls -1", "2026-09-05_11-00-00\ntransfer\nREADME\n2026-09-04_11-00-00")
    dest = LocalDestination(LOCAL_CONFIG, runner)
    names = dest.list_snapshot_names("home")
    assert names == ["2026-09-05_11-00-00", "2026-09-04_11-00-00"]


def test_check_reachable_raises_on_failure(runner):
    runner.expect("true", returncode=255)
    dest = SshDestination(SSH_CONFIG, runner)
    with pytest.raises(RemoteError, match="not reachable"):
        dest.check_reachable()


def test_describe(runner):
    assert "ssh://backup@backup.example.net:22022" in SshDestination(
        SSH_CONFIG, runner
    ).describe()
    assert LocalDestination(LOCAL_CONFIG, runner).describe() == "local:/mnt/backup"


def test_finalize_uses_snapshot_and_delete(runner):
    runner.expect(
        "subvolume show",
        "/mnt/backup/home/2026-09-05_11-00-00\n\tUUID: aaa\n\tReceived UUID: bbb\n",
    )
    dest = LocalDestination(LOCAL_CONFIG, runner)
    dest.finalize(
        Path("/mnt/backup/home/transfer/2026-09-05_11-00-00"),
        Path("/mnt/backup/home/2026-09-05_11-00-00"),
    )
    calls = runner.rendered_calls()
    assert any("subvolume snapshot -r" in c for c in calls)
    assert any("subvolume delete" in c for c in calls)


def test_finalize_rejects_lost_received_uuid(runner):
    runner.expect(
        "subvolume show",
        "/mnt/backup/home/x\n\tUUID: aaa\n\tReceived UUID: -\n",
    )
    dest = LocalDestination(LOCAL_CONFIG, runner)
    with pytest.raises(RemoteError, match="received_uuid"):
        dest.finalize(Path("/mnt/backup/home/transfer/x"), Path("/mnt/backup/home/x"))
