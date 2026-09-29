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


def test_helper_commands_are_sent_bare(runner):
    """With a helper, the key is locked to it via authorized_keys.

    sshd runs the helper itself and passes our command through
    SSH_ORIGINAL_COMMAND, so the client must send the bare verb command and
    must NOT prepend the helper path -- otherwise the helper rejects its own
    path as an unsupported verb (regression test for the "unsupported verb:
    /…/btrfs-remote-backup-helper" failure).
    """
    config = Destination(**{**SSH_CONFIG.__dict__, "helper": "/usr/local/sbin/helper"})
    dest = SshDestination(config, runner)
    dest.exec(["btrfs", "subvolume", "delete", "/mnt/backup-disk/backup/home/x"])
    remote_arg = runner.calls[-1][-1]
    assert remote_arg == "btrfs subvolume delete /mnt/backup-disk/backup/home/x"
    assert "/usr/local/sbin/helper" not in remote_arg
    assert "sudo" not in remote_arg


def test_helper_ping_is_bare_true(runner):
    config = Destination(**{**SSH_CONFIG.__dict__, "helper": "/usr/local/sbin/helper"})
    dest = SshDestination(config, runner)
    dest.exec(["true"], check=False, mutating=False)
    assert runner.calls[-1][-1] == "true"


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


def test_check_reachable_raises_on_failure(runner, tmp_path):
    key = tmp_path / "id_ed25519"
    key.write_text("dummy key")
    key.with_suffix(".pub").write_text("ssh-ed25519 AAAA btrfs-remote-backup")
    config = Destination(**{**SSH_CONFIG.__dict__, "key": key})
    runner.expect("true", returncode=255)
    dest = SshDestination(config, runner)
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

# ---- setup validation ------------------------------------------------------


def _ssh_config_with(tmp_path, **overrides) -> Destination:
    key = tmp_path / "id_ed25519"
    key.write_text("dummy key")
    key.with_name(key.name + ".pub").write_text("ssh-ed25519 AAAA btrfs-remote-backup")
    return Destination(**{**SSH_CONFIG.__dict__, "key": key, **overrides})


def test_validate_setup_accepts_complete_config(tmp_path, runner):
    dest = SshDestination(_ssh_config_with(tmp_path), runner)
    assert dest.validate_setup() == []


def test_validate_setup_no_public_key_is_not_a_problem(tmp_path, runner):
    """Only the private key matters for the connection check; the .pub file
    is an onboarding-time concern, so it must not produce warnings here."""
    config = _ssh_config_with(tmp_path)
    config.key.with_name(config.key.name + ".pub").unlink()
    dest = SshDestination(config, runner)
    assert dest.validate_setup() == []


def test_validate_setup_missing_key_file(tmp_path, runner):
    config = _ssh_config_with(tmp_path, key=Path("/nonexistent/id_backup"))
    dest = SshDestination(config, runner)
    with pytest.raises(RemoteError, match="SSH Key Path does not exist"):
        dest.validate_setup()


def test_validate_setup_requires_user_or_key(tmp_path, runner):
    """No user and no key silently falls back to the local identity --
    a connection check must not claim success in that case."""
    config = _ssh_config_with(tmp_path, user=None, key=None)
    dest = SshDestination(config, runner)
    with pytest.raises(RemoteError, match="SSH User and SSH Key Path"):
        dest.validate_setup()


def test_validate_setup_key_only_is_allowed(tmp_path, runner):
    config = _ssh_config_with(tmp_path, user=None)
    dest = SshDestination(config, runner)
    assert dest.validate_setup() == []


def test_validate_setup_helper_must_be_absolute(tmp_path, runner):
    config = _ssh_config_with(tmp_path, helper="btrfs-remote-backup-helper")
    dest = SshDestination(config, runner)
    with pytest.raises(RemoteError, match="absolute"):
        dest.validate_setup()


def test_validate_setup_lists_all_problems_at_once(tmp_path, runner):
    config = _ssh_config_with(
        tmp_path,
        host="",
        port=0,
        user=None,
        key=None,
        helper="relative/helper",
    )
    dest = SshDestination(config, runner)
    with pytest.raises(RemoteError) as excinfo:
        dest.validate_setup()
    message = str(excinfo.value)
    assert "Remote Host is not set" in message
    assert "SSH Port is invalid" in message
    assert "SSH User and SSH Key Path" in message
    assert "absolute" in message


def test_check_reachable_validates_before_connecting(runner):
    dest = SshDestination(SSH_CONFIG, runner)  # key file does not exist
    with pytest.raises(RemoteError, match="configuration is invalid"):
        dest.check_reachable()
    assert runner.calls == []  # no SSH attempt with a broken setup


def test_local_destination_requires_existing_path(tmp_path, runner):
    config = Destination(type="local", path=tmp_path / "nowhere")
    dest = LocalDestination(config, runner)
    with pytest.raises(RemoteError, match="does not exist"):
        dest.check_reachable()

    (tmp_path / "nowhere").write_text("a file, not a directory")
    with pytest.raises(RemoteError, match="not a directory"):
        dest.check_reachable()

    (tmp_path / "nowhere").unlink()
    (tmp_path / "nowhere").mkdir()
    assert dest.check_reachable() == []


def test_test_command_line_matches_ssh_invocation(tmp_path, runner):
    dest = SshDestination(_ssh_config_with(tmp_path), runner)
    command = dest.test_command_line()
    assert command.startswith("ssh -p 22022")
    assert "-i " in command
    assert "backup@backup.example.net" in command
    assert command.endswith("true")


def test_test_command_line_with_helper_sends_bare_verb(tmp_path, runner):
    config = _ssh_config_with(tmp_path, helper="/usr/local/sbin/helper")
    dest = SshDestination(config, runner)
    assert dest.test_command_line().endswith("backup.example.net true")


def test_local_test_command_line(runner):
    assert LocalDestination(LOCAL_CONFIG, runner).test_command_line() == "true"
