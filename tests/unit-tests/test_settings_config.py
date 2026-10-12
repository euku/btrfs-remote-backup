"""Tests for SettingsWindow build_config_dict and validation."""

from __future__ import annotations

from btrfs_remote_backup.core.setup import parse_config_dict, render_config_toml
from btrfs_remote_backup.gui.settings import has_unsaved_changes, path_problem


def test_build_config_dict_schema():
    config_dict = {
        "version": 2,
        "sources": [
            {"name": "root", "subvolume": "/", "enabled": True},
            {"name": "home", "subvolume": "/home", "enabled": False},
        ],
        "destination": {
            "type": "ssh",
            "path": "/mnt/backup",
            "other_path": "/media/usb",
            "host": "backup.example.com",
            "port": 22,
            "user": "backup",
            "key": "/var/lib/btrfs-remote-backup/ssh/id_ed25519",
            "known_hosts": "/var/lib/btrfs-remote-backup/ssh/known_hosts",
            "bandwidth_limit_kbps": 0,
            "compression": "auto",
        },
        "schedule": {
            "mode": "hourly",
            "custom": None,
            "on_ac_only": True,
            "require_network": "any",
            "skip_if_metered": True,
        },
        "behaviour": {
            "allow_full_send": "ask",
            "notify": "errors",
        },
        "retention": {
            "keep_all_hours": 24,
            "keep_hourly": 48,
            "keep_daily": 14,
            "keep_weekly": 8,
            "keep_monthly": 12,
            "keep_yearly": 3,
        },
        "local_retention": {
            "keep_snapshots": 2,
        },
        "paths": {
            "snapshot_base": "/mnt/btrfs_snapshots",
            "state": "/var/lib/btrfs-remote-backup/state.db",
            "lock": "/run/btrfs-remote-backup.lock",
        },
    }

    parsed = parse_config_dict(config_dict)
    assert parsed.destination.path.as_posix() == "/mnt/backup"
    assert parsed.destination.local_path.as_posix() == "/media/usb"
    rendered = render_config_toml(config_dict)
    assert 'remote_path = "/mnt/backup"' in rendered
    assert 'local_path = "/media/usb"' in rendered
    assert "\npath = " not in rendered
    assert parsed.version == 2
    assert len(parsed.sources) == 2
    assert parsed.sources[0].name == "root"
    assert parsed.destination.host == "backup.example.com"
    assert parsed.schedule.mode == "hourly"


# ---- on-the-fly path validation used by the settings window ----------------


def test_path_problem_accepts_existing_dir(tmp_path):
    assert path_problem(str(tmp_path), "dir") is None


def test_path_problem_missing_path(tmp_path):
    problem = path_problem(str(tmp_path / "nope"), "dir")
    assert problem is not None and "does not exist" in problem


def test_path_problem_wrong_type(tmp_path):
    (tmp_path / "file").write_text("x")
    assert "Not a directory" in path_problem(str(tmp_path / "file"), "dir")
    assert "Not a file" in path_problem(str(tmp_path), "file")


def test_path_problem_relative_is_rejected():
    assert path_problem("relative/path", "dir") == "Path must be absolute."


def test_path_problem_empty_is_neutral():
    assert path_problem("", "dir") is None
    assert path_problem("   ", "file") is None


def test_path_problem_creatable_file(tmp_path):
    # State database / lock file don't exist yet: fine if the parent does...
    assert path_problem(str(tmp_path / "state.db"), "file", must_exist=False) is None
    # ...but not if the parent directory is missing.
    problem = path_problem(str(tmp_path / "missing" / "state.db"), "file", must_exist=False)
    assert problem is not None and "Parent directory" in problem


def test_path_problem_creatable_file_existing_wrong_type(tmp_path):
    (tmp_path / "somedir").mkdir()
    problem = path_problem(str(tmp_path / "somedir"), "file", must_exist=False)
    assert problem is not None and "Not a file" in problem


def test_path_problem_expands_tilde(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".ssh" / "id_backup").write_text("key")
    assert path_problem("~/.ssh/id_backup", "file") is None
    problem = path_problem("~/.ssh/missing", "file")
    assert problem is not None and "does not exist" in problem


def test_has_unsaved_changes():
    form = {"version": 2, "schedule": {"mode": "hourly"}, "sources": []}
    # Still loading: nothing to lose, closing must not ask.
    assert not has_unsaved_changes(None, form)
    assert not has_unsaved_changes(form, dict(form))
    assert has_unsaved_changes(form, {"version": 2, "schedule": {"mode": "daily"}, "sources": []})
    assert has_unsaved_changes(
        form,
        {"version": 2, "schedule": {"mode": "hourly"}, "sources": [{"name": "root"}]},
    )
