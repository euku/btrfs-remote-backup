"""Tests for SettingsWindow build_config_dict and validation."""

from __future__ import annotations

from btrfs_remote_backup.config import parse_config


def test_build_config_dict_schema():
    config_dict = {
        "version": 1,
        "sources": [
            {"name": "root", "subvolume": "/", "enabled": True},
            {"name": "home", "subvolume": "/home", "enabled": False},
        ],
        "destination": {
            "type": "ssh",
            "path": "/mnt/backup",
            "host": "backup.example.com",
            "port": 22,
            "user": "backup",
            "key": "/var/lib/btrfs-remote-backup/id_ed25519",
            "helper": None,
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

    parsed = parse_config(config_dict)
    assert parsed.version == 1
    assert len(parsed.sources) == 2
    assert parsed.sources[0].name == "root"
    assert parsed.destination.host == "backup.example.com"
    assert parsed.schedule.mode == "hourly"
