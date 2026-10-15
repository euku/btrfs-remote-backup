"""Tests for the canonical local and BRB/1 SSH destinations."""

import os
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
    local_write_problems,
    make_destination,
)
from btrfs_remote_backup.errors import RemoteError, summarize_error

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


def test_helper_without_version_warns_to_rerun_setup(monkeypatch, runner, tmp_path):
    monkeypatch.setattr(remote_module, "MINIMUM_HELPER_VERSION", "1.0.0")
    runner.expect("ssh -T", stdout="BRB/1\tHELLO\t1\tzstd\n")
    warnings = SshDestination(ssh_config(tmp_path), runner).check_reachable()
    assert len(warnings) == 1 and "setup again" in warnings[0]


def test_helper_below_minimum_is_refused(monkeypatch):
    monkeypatch.setattr(remote_module, "MINIMUM_HELPER_VERSION", "1.1.0")
    with pytest.raises(RemoteError, match="too old.*setup again"):
        check_helper_version("1.0.5")


def test_helper_that_cannot_read_subvolume_uuids_is_refused():
    # Before 1.2.1 the receiver listed no snapshots and failed every receive,
    # which the client misreported as "a full send is required".
    with pytest.raises(RemoteError, match="too old.*setup again"):
        check_helper_version("1.2.0")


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


class _Statvfs:
    def __init__(self, read_only: bool) -> None:
        self.f_flag = os.ST_RDONLY if read_only else 0


def test_local_write_problems_reports_read_only_daemon_sandbox(tmp_path):
    errors, warnings = local_write_problems(
        tmp_path / "backup" / "home" / "incoming",
        in_daemon=True,
        tree=tmp_path / "backup",
        statvfs=lambda path: _Statvfs(read_only=True),
    )
    assert warnings == []
    assert errors[0].startswith(f"destination {tmp_path} is read-only for the backup daemon")
    assert f"ReadWritePaths={tmp_path / 'backup'}" in errors[0]
    assert "\n" not in errors[0]


def test_local_write_problems_warns_outside_writable_paths_only_outside_daemon():
    writable = _Statvfs(read_only=False)
    _, warnings = local_write_problems(
        Path("/srv/backup"), in_daemon=False, statvfs=lambda p: writable
    )
    assert "outside the daemon's writable paths" in warnings[0]
    for path in ("/media/user/disk/backup", "/run/media/user/disk", "/mnt/backup"):
        assert local_write_problems(
            Path(path), in_daemon=False, statvfs=lambda p: writable
        ) == ([], [])
    # Inside the daemon the sandbox itself is visible through statvfs.
    assert local_write_problems(
        Path("/srv/backup"), in_daemon=True, statvfs=lambda p: writable
    ) == ([], [])


def test_local_write_problems_accepts_foreign_owner(tmp_path):
    # Regression: the daemon keeps CAP_DAC_OVERRIDE (btrfs receive writes into
    # the user-owned directories it recreates), so a disk with another
    # machine's UIDs is writable and must not be reported.
    backup = tmp_path / "backup"
    backup.mkdir(mode=0o700)
    writable = _Statvfs(read_only=False)
    assert local_write_problems(
        backup, in_daemon=True, statvfs=lambda p: writable
    ) == ([], [])


def test_local_ensure_dirs_names_read_only_cause(tmp_path, runner, monkeypatch):
    root = tmp_path / "backup"
    root.mkdir()
    runner.expect("mkdir", returncode=1, stderr="mkdir: cannot create: Read-only file system")
    monkeypatch.setenv("BTRFS_REMOTE_BACKUP_DAEMON", "1")
    monkeypatch.setattr(remote_module.os, "statvfs", lambda path: _Statvfs(read_only=True))
    dest = LocalDestination(Destination(type="local", path=root), runner)
    with pytest.raises(RemoteError) as error:
        dest.ensure_dirs("home")
    first, _, detail = str(error.value).partition("\n")
    assert first.startswith(f"destination {root} is read-only for the backup daemon")
    assert f"ReadWritePaths={root};" not in first  # the hint names the tree, not a subdir
    assert f"ReadWritePaths={root})" in first
    assert "Read-only file system" in detail


def test_local_ensure_dirs_reports_other_mkdir_failures(tmp_path, runner, monkeypatch):
    root = tmp_path / "backup"
    root.mkdir()
    runner.expect("mkdir", returncode=1, stderr="mkdir: No space left on device")
    monkeypatch.setenv("BTRFS_REMOTE_BACKUP_DAEMON", "1")
    monkeypatch.setattr(remote_module.os, "statvfs", lambda path: _Statvfs(read_only=False))
    with pytest.raises(RemoteError, match="cannot create .*: mkdir: No space left on device"):
        LocalDestination(Destination(type="local", path=root), runner).ensure_dirs("home")


def test_local_check_reachable_warns_on_read_only_destination(tmp_path, runner, monkeypatch):
    # A warning, not an error: restoring from a read-only destination works.
    monkeypatch.setenv("BTRFS_REMOTE_BACKUP_DAEMON", "1")
    monkeypatch.setattr(remote_module.os, "statvfs", lambda path: _Statvfs(read_only=True))
    dest = LocalDestination(Destination(type="local", path=tmp_path), runner)
    (warning,) = dest.check_reachable()
    assert "is read-only for the backup daemon" in warning


def test_summarize_error_keeps_command_stderr():
    assert summarize_error("plain cause\ndetails") == "plain cause"
    assert summarize_error("command failed (1): mkdir -p /a\nmkdir: /a: Permission denied\n") == (
        "command failed (1): mkdir -p /a: mkdir: /a: Permission denied"
    )
    assert summarize_error("command failed (1): true") == "command failed (1): true"
    assert summarize_error("") == ""


# ---- destination space (SPACE frames, helper 1.4.0) -------------------------


def test_space_frame_is_recorded_and_cached(runner, tmp_path):
    from btrfs_remote_backup.core.space import load_space

    cache = tmp_path / "state" / "destination-space.json"
    runner.expect("ssh -T", stdout=hello() + "BRB/1\tSPACE\t1000\t400\t600\n")
    dest = make_destination(ssh_config(tmp_path), runner, space_cache=cache)
    assert dest.check_reachable() == []
    assert (dest.space.size, dest.space.used, dest.space.avail) == (1000, 400, 600)
    cached = load_space(cache, dest.describe())
    assert (cached.size, cached.used, cached.avail) == (1000, 400, 600)


def test_space_frame_follows_ok_and_precedes_end(runner, tmp_path):
    # Where the helper places SPACE keeps clients without SPACE support
    # working: _ok() needs OK first, LIST and INVENTORY need END last.
    dest = SshDestination(ssh_config(tmp_path), runner)
    runner.expect("ssh -T", stdout="BRB/1\tOK\tPREPARED\nBRB/1\tSPACE\t10\t4\t6\n")
    dest.ensure_dirs("home")
    assert dest.space.avail == 6
    runner.expect(
        "ssh -T",
        stdout="BRB/1\tSNAPSHOT\t2026-09-05_11-00-00\tu\tr\n"
        "BRB/1\tSPACE\t10\t5\t5\nBRB/1\tEND\n",
    )
    assert dest.list_snapshot_names("home") == ["2026-09-05_11-00-00"]
    assert dest.space.used == 5


def test_malformed_or_missing_space_keeps_the_last_figures(runner, tmp_path):
    cache = tmp_path / "destination-space.json"
    dest = SshDestination(ssh_config(tmp_path), runner, space_cache=cache)
    runner.expect("ssh -T", stdout="BRB/1\tOK\tPREPARED\nBRB/1\tSPACE\t10\t4\t6\n")
    dest.ensure_dirs("home")
    before = cache.read_bytes()
    for stdout in (
        "BRB/1\tOK\tPREPARED\nBRB/1\tSPACE\tlots\t4\t6\n",
        "BRB/1\tOK\tPREPARED\nBRB/1\tSPACE\t10\n",
        "BRB/1\tOK\tPREPARED\nBRB/1\tSPACE\t-1\t4\t6\n",
        "BRB/1\tOK\tPREPARED\n",  # a helper before 1.4.0
    ):
        runner.expect("ssh -T", stdout=stdout)
        dest.ensure_dirs("home")
        assert dest.space.avail == 6
    assert cache.read_bytes() == before


def test_unwritable_space_cache_does_not_fail_the_request(runner, tmp_path):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("")
    dest = SshDestination(ssh_config(tmp_path), runner, space_cache=blocker / "space.json")
    runner.expect("ssh -T", stdout="BRB/1\tOK\tPREPARED\nBRB/1\tSPACE\t10\t4\t6\n")
    dest.ensure_dirs("home")
    assert dest.space.avail == 6


def test_local_destination_measures_space_after_its_actions(runner, tmp_path):
    from test_space import USAGE

    from btrfs_remote_backup.core.space import load_space

    cache = tmp_path / "destination-space.json"
    dest = LocalDestination(Destination(type="local", path=tmp_path), runner, space_cache=cache)
    runner.expect("btrfs filesystem usage -b", stdout=USAGE)
    assert dest.check_reachable() is not None
    assert runner.called_with(f"btrfs filesystem usage -b {tmp_path}")
    assert (dest.space.size, dest.space.used, dest.space.avail) == (
        1073741824, 393216, 953810944,
    )
    assert load_space(cache, dest.describe()) == dest.space

    # Listing (also in a dry run: the command only reads) measures again.
    runner.calls.clear()
    runner.expect("ls -1", stdout="2026-09-05_11-00-00\n")
    assert dest.list_snapshot_names("home") == ["2026-09-05_11-00-00"]
    assert runner.called_with("btrfs filesystem usage -b")


def test_local_destination_keeps_last_space_when_usage_fails(runner, tmp_path):
    from test_space import USAGE

    dest = LocalDestination(Destination(type="local", path=tmp_path), runner)
    runner.expect("btrfs filesystem usage -b", stdout=USAGE)
    dest.refresh_space()
    before = dest.space
    runner.expect("btrfs filesystem usage -b", returncode=1, stderr="not a btrfs filesystem")
    dest.refresh_space()
    assert dest.space == before
