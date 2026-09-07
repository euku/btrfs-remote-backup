from btrfs_remote_backup.core.setup import (
    PRESETS,
    detect_subvolumes,
    generate_ssh_key,
    get_remote_setup_one_liner,
    render_config_toml,
    save_config_toml,
)


def test_presets_valid():
    assert "conservative" in PRESETS
    assert "balanced" in PRESETS
    assert "space-saving" in PRESETS
    for _name, preset in PRESETS.items():
        assert "schedule" in preset
        assert "retention" in preset
        assert "local_retention" in preset


def test_detect_subvolumes(runner):
    sources, warnings = detect_subvolumes(runner)
    assert isinstance(sources, list)
    assert isinstance(warnings, list)


def test_generate_ssh_key(tmp_path, runner):
    key_path = tmp_path / "id_ed25519"
    pub_path = tmp_path / "id_ed25519.pub"

    runner.expect("ssh-keygen")
    pub_path.write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA1234 btrfs-remote-backup")

    kp, pub = generate_ssh_key(key_path, runner)
    assert kp == key_path
    assert "ssh-ed25519" in pub


def test_get_remote_setup_one_liner():
    pub = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA1234 user@host"
    line = get_remote_setup_one_liner(pub, "/mnt/backups")
    assert 'command="/usr/local/sbin/btrfs-remote-backup-helper"' in line
    assert pub in line


def test_render_and_save_config_toml(tmp_path):
    cfg_file = tmp_path / "config.toml"
    data = {
        "version": 1,
        "schedule": {
            "mode": "hourly",
            "on_ac_only": True,
            "require_network": "any",
            "skip_if_metered": True,
        },
        "sources": [
            {"subvolume": str(tmp_path / "root"), "name": "root", "enabled": True},
            {"subvolume": str(tmp_path / "home"), "name": "home", "enabled": True},
        ],
        "destination": {
            "type": "ssh",
            "host": "backup.example.com",
            "port": 22,
            "user": "backupuser",
            "path": "/mnt/backups",
            "key": str(tmp_path / "id_ed25519"),
            "helper": "/usr/local/sbin/btrfs-remote-backup-helper",
        },
        "retention": {
            "keep_all_hours": 24,
            "keep_hourly": 48,
            "keep_daily": 14,
            "keep_weekly": 8,
            "keep_monthly": 12,
            "keep_yearly": 3,
        },
        "local_retention": {"keep_snapshots": 2},
        "behaviour": {"allow_full_send": "ask", "notify": "errors"},
    }

    toml_text = render_config_toml(data)
    assert "[schedule]" in toml_text
    assert "[[source]]" in toml_text
    assert "[destination]" in toml_text

    (tmp_path / "root").mkdir()
    (tmp_path / "home").mkdir()

    config_obj = save_config_toml(data, cfg_file)
    assert cfg_file.exists()
    assert config_obj.destination.host == "backup.example.com"
    assert len(config_obj.sources) == 2
