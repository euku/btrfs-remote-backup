from pathlib import Path

from btrfs_remote_backup.core.setup import (
    PRESETS,
    detect_subvolumes,
    ensure_config_file,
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


def test_setup_seeds_missing_config_from_packaged_example(tmp_path):
    path = tmp_path / "etc" / "config.toml"
    assert ensure_config_file(path) is True
    assert "version = 2" in path.read_text()
    original = path.read_text()
    assert ensure_config_file(path) is False
    assert path.read_text() == original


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
    assert 'command="/usr/bin/sudo -n /usr/local/libexec/btrfs-remote-backup-receiver --stdio"' in line
    assert "no-port-forwarding" in line
    assert "no-pty" in line
    assert "/mnt/backups" not in line
    assert pub in line


def test_render_and_save_config_toml(tmp_path):
    cfg_file = tmp_path / "config.toml"
    data = {
        "version": 2,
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
            "known_hosts": str(tmp_path / "known_hosts"),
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
        "paths": {
            "snapshot_base": str(tmp_path / "snaps"),
            "state": str(tmp_path / "state.db"),
            "lock": str(tmp_path / "run.lock"),
        },
    }

    toml_text = render_config_toml(data)
    assert "[schedule]" in toml_text
    assert "[[source]]" in toml_text
    assert "[destination]" in toml_text
    assert "[paths]" in toml_text

    (tmp_path / "root").mkdir()
    (tmp_path / "home").mkdir()

    config_obj = save_config_toml(data, cfg_file)
    assert cfg_file.exists()
    assert config_obj.destination.host == "backup.example.com"
    assert len(config_obj.sources) == 2
    # Regression: the Paths & Advanced tab used to be dropped on save.
    assert config_obj.snapshot_base == tmp_path / "snaps"
    assert config_obj.state_path == tmp_path / "state.db"
    assert config_obj.lock_path == tmp_path / "run.lock"


# ---- per-subvolume warning checks (shared by CLI setup and GUI) -----------


def test_check_subvolume_warnings_clean(tmp_path):
    from btrfs_remote_backup.core.setup import check_subvolume_warnings

    assert check_subvolume_warnings(tmp_path) == []


def test_check_subvolume_warnings_missing_path(tmp_path):
    from btrfs_remote_backup.core.setup import check_subvolume_warnings

    warnings = check_subvolume_warnings(tmp_path / "nope")
    assert any("does not exist" in w for w in warnings)


def test_check_subvolume_warnings_docker_and_libvirt(tmp_path):
    from btrfs_remote_backup.core.setup import check_subvolume_warnings

    (tmp_path / "var/lib/docker").mkdir(parents=True)
    (tmp_path / "var/lib/libvirt").mkdir(parents=True)
    warnings = check_subvolume_warnings(tmp_path)
    assert any("Docker" in w for w in warnings)
    assert any("libvirt" in w for w in warnings)


def test_check_subvolume_warnings_scoped_to_subvolume(tmp_path):
    from btrfs_remote_backup.core.setup import check_subvolume_warnings

    (tmp_path / "root" / "var/lib/docker").mkdir(parents=True)
    (tmp_path / "home").mkdir()
    assert any(
        "Docker" in w for w in check_subvolume_warnings(tmp_path / "root")
    )
    assert check_subvolume_warnings(tmp_path / "home") == []


def test_check_subvolume_warnings_active_swapfile(tmp_path):
    from btrfs_remote_backup.core.setup import check_subvolume_warnings

    swaps = tmp_path / "swaps"
    swaps.write_text(
        "Filename                                Type      Size     Used Priority\n"
        f"{tmp_path}/swapfile                       file      2097148  0    -2\n"
    )
    warnings = check_subvolume_warnings(tmp_path, swaps_path=swaps)
    assert any("swapfile" in w.lower() for w in warnings)


def test_check_subvolume_warnings_swap_partition_is_ignored(tmp_path):
    from btrfs_remote_backup.core.setup import check_subvolume_warnings

    swaps = tmp_path / "swaps"
    swaps.write_text(
        "Filename                                Type      Size     Used Priority\n"
        "/dev/sda2                               partition 2097148  0    -2\n"
    )
    assert check_subvolume_warnings(tmp_path, swaps_path=swaps) == []


def test_active_swapfiles_parses_only_files(tmp_path):
    from btrfs_remote_backup.core.setup import active_swapfiles

    swaps = tmp_path / "swaps"
    swaps.write_text(
        "Filename                                Type      Size     Used Priority\n"
        "/swapfile                               file      2097148  0    -2\n"
        "/dev/sda2                               partition 2097148  0    -2\n"
    )
    assert active_swapfiles(swaps) == [Path("/swapfile")]


def test_active_swapfiles_missing_proc(tmp_path):
    from btrfs_remote_backup.core.setup import active_swapfiles

    assert active_swapfiles(tmp_path / "missing") == []
