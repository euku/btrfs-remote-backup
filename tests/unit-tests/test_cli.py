"""CLI smoke tests driven through ``main()`` with a real temp config."""

from __future__ import annotations

import pytest

from btrfs_remote_backup.cli.main import main

CONFIG_TEMPLATE = """\
version = 1
[paths]
snapshot_base = "{base}/snaps"
state = "{base}/state.db"
lock = "{base}/run.lock"
[[source]]
subvolume = "{base}/live/home"
name = "home"
[destination]
type = "local"
path = "{base}/dest"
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
