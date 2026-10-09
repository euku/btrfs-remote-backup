"""Tests for the canonical local and BRB/1 SSH destinations."""

import sys
from pathlib import Path

import pytest

from btrfs_remote_backup.config import Destination, RetentionPolicy
from btrfs_remote_backup.core import remote as remote_module
from btrfs_remote_backup.core.remote import (
    EXPECTED_HELPER_VERSION,
    LocalDestination,
    SshDestination,
    check_helper_version,
    make_destination,
)
from btrfs_remote_backup.errors import RemoteError

LOCAL_CONFIG = Destination(type="local", path=Path("/mnt/backup"))


def ssh_config(tmp_path: Path, **overrides) -> Destination:
    key = tmp_path / "id_ed25519"
    key.write_text("private")
    values = {
        "type": "ssh",
        "host": "backup.example.net",
        "port": 22022,
        "user": "btrfs-backup",
        "key": key,
        "known_hosts": None,
        "path": Path("/mnt/backup-disk/backup"),
    }
    values.update(overrides)
    return Destination(**values)


def hello(version: str = EXPECTED_HELPER_VERSION) -> str:
    return f"BRB/1\tHELLO\t1\tzstd\t{version}\n"


def test_make_destination_dispatch(runner, tmp_path):
    assert isinstance(make_destination(ssh_config(tmp_path), runner), SshDestination)
    assert isinstance(make_destination(LOCAL_CONFIG, runner), LocalDestination)


def test_ssh_base_has_no_remote_command(runner, tmp_path):
    dest = SshDestination(ssh_config(tmp_path), runner)
    argv = dest.ssh_base()
    assert argv[:3] == ["ssh", "-T", "-p"]
    assert "BatchMode=yes" in argv
    assert "RequestTTY=no" in argv
    assert "-i" in argv
    assert argv[-1] == "btrfs-backup@backup.example.net"
    # The forced key selects the receiver. There must be no shell command arg.
    assert len(argv) == argv.index(argv[-1]) + 1


def test_check_reachable_requires_and_negotiates_hello(runner, tmp_path):
    runner.expect("ssh -T", stdout=hello())
    dest = SshDestination(ssh_config(tmp_path), runner)
    assert dest.check_reachable() == []
    assert dest.protocol_version == "BRB/1"
    assert dest.receiver_capabilities == {"zstd"}
    assert dest.can_compress


def test_helper_version_current_has_no_warning(runner, tmp_path):
    runner.expect("ssh -T", stdout=hello())
    dest = SshDestination(ssh_config(tmp_path), runner)
    assert dest.check_reachable() == []
    assert dest.helper_version == EXPECTED_HELPER_VERSION


def test_helper_without_version_warns_to_rerun_setup(runner, tmp_path):
    runner.expect("ssh -T", stdout="BRB/1\tHELLO\t1\tzstd\n")
    warnings = SshDestination(ssh_config(tmp_path), runner).check_reachable()
    assert len(warnings) == 1 and "setup again" in warnings[0]


def test_helper_below_minimum_is_refused(monkeypatch):
    monkeypatch.setattr(remote_module, "MINIMUM_HELPER_VERSION", "1.1.0")
    with pytest.raises(RemoteError, match="too old.*setup again"):
        check_helper_version("1.0.5")


def test_helper_with_newer_major_is_refused():
    with pytest.raises(RemoteError, match="update btrfs-remote-backup"):
        check_helper_version("99.0.0")


def test_helper_garbage_version_is_refused():
    with pytest.raises(RemoteError, match="invalid version"):
        check_helper_version("banana")


def test_protocol_version_mismatch_is_rejected(runner, tmp_path):
    runner.expect("ssh -T", stdout="BRB/1\tHELLO\t9\tnone\n")
    with pytest.raises(RemoteError, match="incompatible"):
        SshDestination(ssh_config(tmp_path), runner).check_reachable()


def test_raw_remote_commands_are_rejected(runner, tmp_path):
    dest = SshDestination(ssh_config(tmp_path), runner)
    with pytest.raises(RemoteError, match="raw remote commands"):
        dest.exec(["btrfs", "subvolume", "delete", "/danger"])
    result = dest.exec(["rm", "-rf", "/danger"], check=False)
    assert not result.ok
    assert "disabled" in result.stderr
    assert runner.calls == []


def test_receive_is_a_fixed_protocol_stream_with_no_path_command(runner, tmp_path):
    dest = SshDestination(ssh_config(tmp_path), runner)
    preamble = dest.receive_preamble("home", "2026-09-05_11-00-00", "uuid-1")
    assert preamble == "BRB/1\tRECEIVE\thome\t2026-09-05_11-00-00\tuuid-1\tnone"
    argv = dest.receive_argv(Path("/ignored/client/path"))
    assert argv == dest.ssh_base()
    assert "/ignored/client/path" not in argv


def test_send_restore_uses_local_request_wrapper(runner, tmp_path):
    dest = SshDestination(ssh_config(tmp_path), runner)
    argv = dest.send_argv("home", "2026-09-05_11-00-00")
    assert argv[0] == sys.executable
    assert argv[1].endswith("/btrfs_remote_backup/core/protocol.py")
    assert argv[2] == "request"
    assert "BRB/1\tSEND\thome\t2026-09-05_11-00-00" in argv
    assert "--" in argv
    assert argv[argv.index("--") + 1 :] == dest.ssh_base()


def test_prepare_recover_and_retention_are_structured_requests(runner, tmp_path):
    runner.expect("ssh -T", stdout="BRB/1\tOK\tPREPARED\n")
    dest = SshDestination(ssh_config(tmp_path), runner)
    dest.ensure_dirs("home")
    assert runner.calls[-1] == dest.ssh_base()

    runner.responses.clear()
    runner.expect("ssh -T", stdout="BRB/1\tOK\tRECOVERED\n")
    dest.clean_transfer_dir("home")

    runner.responses.clear()
    runner.expect("ssh -T", stdout="BRB/1\tOK\tRETENTION_SET\n")
    dest.set_retention(RetentionPolicy())
    assert all(call[0] == "ssh" for call in runner.calls)
    assert all("sudo" not in call for call in runner.rendered_calls())


def test_inventory_maps_received_uuid_to_snapshot_identity(runner, tmp_path):
    runner.expect(
        "ssh -T",
        stdout=(
            "BRB/1\tSNAPSHOT\t2026-09-05_11-00-00\tlocal-uuid\tremote-uuid\n"
            "BRB/1\tSNAPSHOT\t2026-09-04_11-00-00\tlocal-2\t-\n"
            "BRB/1\tEND\n"
        ),
    )
    snapshots = SshDestination(ssh_config(tmp_path), runner).list_snapshots("home")
    assert [snapshot.uuid for snapshot in snapshots] == ["remote-uuid", "local-2"]
    assert snapshots[0].location == "remote"


def test_stat_missing_snapshot_is_nonfatal_for_identity_lookup(runner, tmp_path):
    runner.expect("ssh -T", stdout="BRB/1\tERROR\tnot-found\n", returncode=1)
    dest = SshDestination(ssh_config(tmp_path), runner)
    assert dest.received_uuid(dest.source_dir("home") / "2026-09-05_11-00-00") is None


def test_stat_and_finalize_require_received_uuid(runner, tmp_path):
    runner.expect("ssh -T", stdout="BRB/1\tSTAT\tlocal\tremote\n")
    dest = SshDestination(ssh_config(tmp_path), runner)
    dest.finalize(
        dest.transfer_dir("home") / "2026-09-05_11-00-00",
        dest.source_dir("home") / "2026-09-05_11-00-00",
    )
    runner.responses.clear()
    runner.expect("ssh -T", stdout="BRB/1\tSTAT\tlocal\t-\n")
    with pytest.raises(RemoteError, match="received_uuid"):
        dest.finalize(
            dest.transfer_dir("home") / "2026-09-05_11-00-00",
            dest.source_dir("home") / "2026-09-05_11-00-00",
        )


def test_finalize_path_escape_is_rejected(runner, tmp_path):
    dest = SshDestination(ssh_config(tmp_path), runner)
    with pytest.raises(RemoteError, match="outside|not a final"):
        dest.finalize(Path("/tmp/incoming/x"), Path("/mnt/other/home/x"))


def test_remote_delete_is_not_an_operation(runner, tmp_path):
    dest = SshDestination(ssh_config(tmp_path), runner)
    with pytest.raises(RemoteError, match="individual remote deletion"):
        dest.delete_snapshot(dest.source_dir("home") / "2026-09-05_11-00-00")


def test_validate_setup_rejects_missing_key_and_known_hosts_parent(tmp_path, runner):
    config = ssh_config(
        tmp_path,
        key=tmp_path / "missing",
        known_hosts=tmp_path / "not-there" / "known_hosts",
    )
    with pytest.raises(RemoteError) as error:
        SshDestination(config, runner).validate_setup()
    assert "SSH Key Path does not exist" in str(error.value)
    assert "known-hosts parent" in str(error.value)


def test_local_destination_does_not_use_ssh(runner, tmp_path):
    path = tmp_path / "backup"
    path.mkdir()
    dest = LocalDestination(Destination(type="local", path=path), runner)
    dest.exec(["btrfs", "subvolume", "delete", str(path / "x")])
    assert not runner.called_with("ssh")


def test_local_destination_checks_directory(tmp_path, runner):
    dest = LocalDestination(Destination(type="local", path=tmp_path / "missing"), runner)
    with pytest.raises(RemoteError, match="does not exist"):
        dest.check_reachable()


def test_local_receive_argv_is_plain_btrfs(runner):
    assert LocalDestination(LOCAL_CONFIG, runner).receive_argv(Path("/mnt/backup/incoming")) == [
        "btrfs",
        "receive",
        "/mnt/backup/incoming",
    ]
