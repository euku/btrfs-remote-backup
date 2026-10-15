"""CLI smoke tests driven through ``main()`` with a real temp config."""

from __future__ import annotations

from pathlib import Path

import pytest

from btrfs_remote_backup.cli.main import (
    _apply_existing_setup_defaults,
    _complete_setup_inputs,
    build_parser,
    main,
)

CONFIG_TEMPLATE = """\
version = 2
[paths]
snapshot_base = "{base}/snaps"
state = "{base}/state.db"
lock = "{base}/run.lock"
[[source]]
subvolume = "{base}/live/home"
name = "home"
[destination]
type = "local"
local_path = "{base}/dest"
{extra}
"""


@pytest.fixture
def config_file(tmp_path):
    def make(extra: str = "") -> str:
        (tmp_path / "live" / "home").mkdir(parents=True, exist_ok=True)
        (tmp_path / "snaps").mkdir(exist_ok=True)
        (tmp_path / "dest").mkdir(exist_ok=True)
        path = tmp_path / "config.toml"
        path.write_text(CONFIG_TEMPLATE.format(base=tmp_path, extra=extra))
        return str(path)

    return make


def test_setup_noninteractive_admin_arguments_get_canonical_defaults(monkeypatch):
    args = build_parser().parse_args(["setup", "--admin", "admin@backup.example"])
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    _apply_existing_setup_defaults(args, {})
    _complete_setup_inputs(args)
    assert args.type == "ssh"
    assert args.host == "backup.example"
    assert args.user == "btrfs-backup"
    assert args.port == 22
    assert args.retention_preset == "balanced"


def test_setup_admin_user_name_composes_with_host(monkeypatch):
    # A bare --admin user name is composed with the already-known host.
    args = build_parser().parse_args(
        ["setup", "--admin", "root", "--host", "backup.example"]
    )
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    _apply_existing_setup_defaults(args, {})
    _complete_setup_inputs(args)
    assert args.host == "backup.example"
    assert args.admin == "root@backup.example"


ORIGINAL_EXAMPLE = """\
version = 1
[[source]]
subvolume = "/"
name = "root"
enabled = true
[destination]
type = "ssh"
host = "backup.example.net"
port = 22022
user = "backup"
key = "/var/lib/btrfs-remote-backup/id_ed25519"
remote_path = "/mnt/backup-disk/btrfs-send-laptop"
[retention.remote]
keep_daily = 14
keep_yearly = 3
[retention.local]
keep_snapshots = 2
"""


def test_setup_uses_existing_example_without_host_flag(tmp_path, monkeypatch, capsys):
    config = tmp_path / "config.toml"
    config.write_text(ORIGINAL_EXAMPLE)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    monkeypatch.setattr(
        "btrfs_remote_backup.core.setup.generate_ssh_key",
        lambda path, runner=None: (path, "ssh-ed25519 AAAA"),
    )

    assert main(["-c", str(config), "setup", "--no-first-backup"]) == 0

    written = config.read_text()
    assert "version = 2" in written
    assert 'host = "backup.example.net"' in written
    assert "port = 22022" in written
    assert 'user = "backup"' in written
    assert 'remote_path = "/mnt/backup-disk/btrfs-send-laptop"' in written
    assert "keep_daily = 14" in written
    out = capsys.readouterr().out
    assert "Upgrading configuration version 1 to 2" in out
    assert "--host or --admin is required" not in out


def test_setup_creates_missing_config_from_example(tmp_path, monkeypatch, capsys):
    config = tmp_path / "etc" / "config.toml"
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    monkeypatch.setattr(
        "btrfs_remote_backup.core.setup.generate_ssh_key",
        lambda path, runner=None: (path, "ssh-ed25519 AAAA"),
    )

    assert main(["-c", str(config), "setup", "--no-first-backup"]) == 0

    assert config.is_file()
    written = config.read_text()
    assert "version = 2" in written
    assert 'host = "backup.example.net"' in written
    assert "Created initial configuration from config.example.toml" in capsys.readouterr().out


def test_setup_without_destination_reports_a_clean_error(tmp_path, monkeypatch, capsys):
    config = tmp_path / "config.toml"
    config.write_text(
        'version = 2\n[[source]]\nsubvolume = "/"\nname = "root"\n'
        '[destination]\ntype = "ssh"\nremote_path = "/mnt/backup"\n'
    )
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)

    assert main(["-c", str(config), "setup", "--no-first-backup"]) == 3
    assert "configuration error" in capsys.readouterr().err


def test_config_command(config_file, capsys):
    assert main(["-c", config_file(), "config"]) == 0
    out = capsys.readouterr().out
    assert "destination       = local:" in out
    assert "home" in out


def test_check_command_passes(config_file, capsys):
    assert main(["-c", config_file(), "check"]) == 0
    assert "reachable" in capsys.readouterr().out


def test_check_reports_missing_source(config_file, tmp_path, capsys):
    path = config_file()
    (tmp_path / "live" / "home").rmdir()
    assert main(["-c", path, "check"]) == 1
    assert "MISSING" in capsys.readouterr().out


def _systemd_reports_running(monkeypatch):
    import shutil

    from btrfs_remote_backup.core import sysd

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        sysd,
        "daemon_diagnostic",
        lambda: "LoadState=loaded ActiveState=active SubState=running",
    )


def test_check_flags_running_daemon_without_bus_name(config_file, monkeypatch, capsys):
    """systemd can see the process alive while it has dropped off the bus."""
    import sys

    cli_main = sys.modules["btrfs_remote_backup.cli.main"]

    _systemd_reports_running(monkeypatch)
    monkeypatch.setattr(cli_main, "_daemon_on_bus", lambda: False)
    assert main(["-c", config_file(), "check"]) == 1
    out = capsys.readouterr().out
    assert "NOT reachable on D-Bus" in out
    assert "systemctl restart" in out


@pytest.mark.parametrize("on_bus", [True, None])
def test_check_accepts_running_daemon_on_bus(config_file, monkeypatch, capsys, on_bus):
    import sys

    cli_main = sys.modules["btrfs_remote_backup.cli.main"]

    _systemd_reports_running(monkeypatch)
    monkeypatch.setattr(cli_main, "_daemon_on_bus", lambda: on_bus)
    assert main(["-c", config_file(), "check"]) == 0
    assert "daemon: running\n" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("state", "code", "line"),
    [
        ((True, True), 0, "schedule hourly: timer active"),
        ((False, False), 1, "schedule hourly: timer NOT ACTIVE"),
        ((True, False), 1, "schedule hourly: timer NOT ACTIVE"),
        (None, 0, None),
    ],
)
def test_check_compares_timer_with_schedule(config_file, monkeypatch, capsys, state, code, line):
    from btrfs_remote_backup.daemon import scheduler

    monkeypatch.setattr(scheduler, "timer_state", lambda: state)
    assert main(["-c", config_file(), "check"]) == code
    out = capsys.readouterr().out
    if line:
        assert line in out
    else:
        assert "schedule" not in out


def test_missing_config_returns_config_error_code(tmp_path):
    assert main(["-c", str(tmp_path / "nope.toml"), "config"]) == 3


def test_list_command_on_empty_setup(config_file, capsys):
    assert main(["-c", config_file(), "list"]) == 0
    out = capsys.readouterr().out
    assert "local  (0)" in out
    assert "remote (0)" in out


def test_status_with_no_history(config_file, capsys):
    assert main(["-c", config_file(), "status"]) == 0
    assert "No backup runs" in capsys.readouterr().out


def test_backup_dry_run_blocks_full_send_by_default(config_file):
    # Nothing on the destination yet, allow_full_send defaults to "ask".
    assert main(["-c", config_file(), "backup", "--dry-run"]) == 1


def test_backup_dry_run_succeeds_with_full_flag(config_file, capsys):
    assert main(["-c", config_file(), "backup", "--dry-run", "--full"]) == 0


def test_backup_dry_run_records_history(config_file, capsys):
    path = config_file()
    main(["-c", path, "backup", "--dry-run", "--full"])
    capsys.readouterr()
    assert main(["-c", path, "status"]) == 0
    out = capsys.readouterr().out
    assert "success" in out
    assert "home" in out
    assert "TRANSFERRED" in out
    assert "DURATION" in out


def test_status_shows_size_and_duration(config_file, capsys):
    from datetime import datetime, timedelta
    from pathlib import Path

    from btrfs_remote_backup.config import load_config
    from btrfs_remote_backup.state import StateStore

    path = config_file()
    started = datetime(2026, 9, 5, 12, 0, 0)
    with StateStore(load_config(Path(path)).state_path) as state:
        run_id = state.start_run("home", started)
        state.finish_run(
            run_id,
            status="success",
            finished=started + timedelta(minutes=2, seconds=5),
            bytes_sent=5 * 1024 * 1024,
        )
    assert main(["-c", path, "status"]) == 0
    # Line 0 is the destination space, then a blank line and the header.
    row = capsys.readouterr().out.splitlines()[3]
    assert "5.0 MB" in row
    assert "2:05" in row


def test_unknown_source_is_a_config_error(config_file):
    assert main(["-c", config_file(), "backup", "--dry-run", "nosuch"]) == 3


def test_allow_full_send_always_needs_no_flag(config_file):
    extra = '[behaviour]\nallow_full_send = "always"\n'
    assert main(["-c", config_file(extra), "backup", "--dry-run"]) == 0


def test_disabled_source_is_skipped(config_file, tmp_path):
    path = tmp_path / "config.toml"
    (tmp_path / "live" / "home").mkdir(parents=True, exist_ok=True)
    config_file()
    path.write_text(
        path.read_text().replace('name = "home"', 'name = "home"\nenabled = false')
    )
    assert main(["-c", str(path), "backup", "--dry-run"]) == 0


def test_prune_dry_run(config_file, capsys):
    assert main(["-c", config_file(), "prune", "--dry-run"]) == 0
    assert "nothing to prune" in capsys.readouterr().out


def test_lock_is_held_during_backup(config_file, tmp_path):
    from btrfs_remote_backup.core.lock import RunLock

    path = config_file()
    lock = RunLock(tmp_path / "run.lock")
    lock.acquire()
    try:
        assert main(["-c", path, "backup", "--dry-run", "--full"]) == 2
    finally:
        lock.release()


def test_setup_interactive_asks_for_admin_with_guessed_key(monkeypatch, tmp_path):
    args = build_parser().parse_args(["setup", "--host", "backup.example"])
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr(
        "btrfs_remote_backup.core.setup.guess_private_key",
        lambda: tmp_path / "id_ed25519",
    )
    # host, port, user, path accept their shown defaults; then a bare admin
    # user name (composed with the host) and the guessed key default; the
    # retention preset accepts its default last.
    answers = iter(["", "", "", "", "root", "", ""])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))

    _apply_existing_setup_defaults(args, {})
    _complete_setup_inputs(args)

    assert args.type == "ssh"
    assert args.host == "backup.example"
    assert args.port == 22
    assert args.admin == "root@backup.example"
    assert args.admin_key == tmp_path / "id_ed25519"
    assert args.user == "btrfs-backup"
    assert args.retention_preset == "balanced"


def test_setup_interactive_asks_for_host_port_and_path(monkeypatch):
    # Regression: host name, port and remote path must always be asked for
    # interactively -- nothing may be used without being shown first.
    args = build_parser().parse_args(["setup"])
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    answers = iter(
        [
            "ssh",
            "backup.example.net",
            "22022",
            "btrfs-backup",
            "/mnt/backup-disk/btrfs-remote-backup",
            "root",
            "",
            "",
        ]
    )
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))

    _apply_existing_setup_defaults(args, {})
    _complete_setup_inputs(args)

    assert args.type == "ssh"
    assert args.host == "backup.example.net"
    assert args.port == 22022
    assert args.user == "btrfs-backup"
    assert args.path == "/mnt/backup-disk/btrfs-remote-backup"
    assert args.admin == "root@backup.example.net"


def test_setup_interactive_asks_even_when_config_knows_values(monkeypatch):
    # Values from the current configuration become prompt defaults, but the
    # prompts still happen.
    args = build_parser().parse_args(["setup"])
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    answers = iter(["", "", "", "", "", ""])  # accept every shown default
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))

    seed = {
        "destination": {
            "type": "ssh",
            "host": "backup.example.net",
            "port": 22022,
            "user": "btrfs-backup",
            "path": "/mnt/backup-disk/btrfs-remote-backup",
        }
    }
    _apply_existing_setup_defaults(args, seed)
    _complete_setup_inputs(args)

    assert args.host == "backup.example.net"
    assert args.port == 22022
    assert args.user == "btrfs-backup"
    assert args.path == "/mnt/backup-disk/btrfs-remote-backup"
    assert args.admin is None, "empty admin answer still skips provisioning"


def test_setup_interactive_skips_provisioning_without_admin(monkeypatch):
    args = build_parser().parse_args(["setup", "--host", "backup.example"])
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    answers = iter(["", "", "", "", "", ""])  # empty admin -> no provisioning
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))

    _apply_existing_setup_defaults(args, {})
    _complete_setup_inputs(args)

    assert args.admin is None
    assert args.admin_key is None


def test_setup_admin_key_flag_is_kept(monkeypatch, tmp_path):
    key = tmp_path / "custom_key"
    args = build_parser().parse_args(
        ["setup", "--admin", "root@backup.example", "--admin-key", str(key)]
    )
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)

    _apply_existing_setup_defaults(args, {})
    _complete_setup_inputs(args)

    assert args.admin == "root@backup.example"
    assert args.admin_key == key
    assert args.host == "backup.example"


def _ssh_status_config(tmp_path):
    from btrfs_remote_backup.config import Config, Destination

    return Config(
        state_path=tmp_path / "state.db",
        destination=Destination(
            type="ssh", host="nas", user="btrfs-backup", path=Path("/srv/backup")
        ),
    )


def test_status_shows_cached_destination_space(tmp_path, capsys):
    from datetime import datetime

    from btrfs_remote_backup.cli.main import cmd_status
    from btrfs_remote_backup.core.remote import describe_destination
    from btrfs_remote_backup.core.space import DestinationSpace, save_space

    config = _ssh_status_config(tmp_path)
    args = build_parser().parse_args(["status"])
    # Shown before the history, even when there is none yet.
    assert cmd_status(args, config) == 0
    out = capsys.readouterr().out
    assert "Destination space: not reported yet" in out
    assert "No backup runs" in out

    save_space(
        tmp_path / "destination-space.json",
        describe_destination(config.destination),
        DestinationSpace(1024**4, 256 * 1024**3, 768 * 1024**3, datetime(2026, 10, 15, 9, 5)),
    )
    assert cmd_status(args, config) == 0
    out = capsys.readouterr().out
    assert (
        "Destination space: Size 1.0 TB, used 256 GB (25%), available 768 GB "
        "(as of 2026-10-15 09:05)"
    ) in out


def test_status_shows_space_for_a_local_destination_too(tmp_path, capsys):
    from btrfs_remote_backup.cli.main import cmd_status
    from btrfs_remote_backup.config import Config, Destination

    config = Config(
        state_path=tmp_path / "state.db", destination=Destination(type="local", path=tmp_path)
    )
    assert cmd_status(build_parser().parse_args(["status"]), config) == 0
    assert "Destination space: not reported yet" in capsys.readouterr().out
