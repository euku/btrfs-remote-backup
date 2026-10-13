import tomllib
from pathlib import Path

import pytest

from btrfs_remote_backup.config import load_config, parse_config
from btrfs_remote_backup.errors import ConfigError

EXAMPLE = Path(__file__).resolve().parents[2] / "data/config/config.example.toml"

MINIMAL = {
    "version": 2,
    "source": [{"subvolume": "/home", "name": "home"}],
    "destination": {"type": "local", "local_path": "/mnt/backup"},
}


def test_example_config_is_valid():
    with EXAMPLE.open("rb") as handle:
        config = parse_config(tomllib.load(handle))
    assert [s.name for s in config.sources] == ["root", "home"]
    assert config.destination.host == "backup.example.net"
    assert config.destination.port == 22022
    assert config.retention.keep_daily == 14
    assert config.behaviour.allow_full_send == "ask"


def test_minimal_config_gets_defaults():
    config = parse_config(MINIMAL)
    assert config.destination.type == "local"
    assert config.local_retention.keep_snapshots == 2
    assert config.schedule.mode == "hourly"


def test_source_name_defaults_to_basename():
    config = parse_config({**MINIMAL, "source": [{"subvolume": "/var/lib/data"}]})
    assert config.sources[0].name == "data"


def test_root_subvolume_gets_name_root():
    config = parse_config({**MINIMAL, "source": [{"subvolume": "/"}]})
    assert config.sources[0].name == "root"


def test_rejects_unknown_version():
    with pytest.raises(ConfigError, match="unsupported config version"):
        parse_config({**MINIMAL, "version": 99})


def test_rejects_missing_sources():
    with pytest.raises(ConfigError, match="no \\[\\[source\\]\\]"):
        parse_config({"version": 2, "destination": {"type": "local", "local_path": "/x"}})


def test_rejects_duplicate_source_names():
    data = {
        **MINIMAL,
        "source": [
            {"subvolume": "/home", "name": "home"},
            {"subvolume": "/srv", "name": "home"},
        ],
    }
    with pytest.raises(ConfigError, match="duplicate source name"):
        parse_config(data)


def test_rejects_relative_subvolume():
    with pytest.raises(ConfigError, match="must be absolute"):
        parse_config({**MINIMAL, "source": [{"subvolume": "home", "name": "home"}]})


def test_rejects_ssh_without_host():
    with pytest.raises(ConfigError, match="requires a host"):
        parse_config({**MINIMAL, "destination": {"type": "ssh", "remote_path": "/mnt/b"}})


def test_rejects_bad_full_send_mode():
    with pytest.raises(ConfigError, match="allow_full_send"):
        parse_config({**MINIMAL, "behaviour": {"allow_full_send": "maybe"}})


def test_rejects_custom_schedule_without_expression():
    with pytest.raises(ConfigError, match="requires a 'custom'"):
        parse_config({**MINIMAL, "schedule": {"mode": "custom"}})


def test_enabled_sources_filter():
    data = {
        **MINIMAL,
        "source": [
            {"subvolume": "/home", "name": "home"},
            {"subvolume": "/srv", "name": "srv", "enabled": False},
        ],
    }
    config = parse_config(data)
    assert [s.name for s in config.enabled_sources()] == ["home"]


def test_source_by_name_raises_for_unknown():
    config = parse_config(MINIMAL)
    with pytest.raises(ConfigError, match="no such source"):
        config.source_by_name("nope")


def test_missing_file_message(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "absent.toml")


def test_invalid_toml(tmp_path):
    bad = tmp_path / "bad.toml"
    bad.write_text("this is = = not toml")
    with pytest.raises(ConfigError, match="invalid TOML"):
        load_config(bad)


def test_each_destination_type_reads_its_own_path_key():
    ssh = parse_config(
        {**MINIMAL, "destination": {"type": "ssh", "host": "h",
                                    "remote_path": "/srv/b", "local_path": "/mnt/usb"}}
    )
    assert ssh.destination.path == Path("/srv/b")
    assert ssh.destination.local_path == Path("/mnt/usb")
    local = parse_config(
        {**MINIMAL, "destination": {"type": "local",
                                    "remote_path": "/srv/b", "local_path": "/mnt/usb"}}
    )
    assert local.destination.path == Path("/mnt/usb")
    assert local.destination.remote_path == Path("/srv/b")


def test_old_destination_path_key_is_rejected_with_the_new_names():
    with pytest.raises(ConfigError, match="remote_path.*local_path"):
        parse_config({**MINIMAL, "destination": {"type": "local", "path": "/mnt/b"}})


def test_missing_path_for_the_active_type_is_an_error():
    with pytest.raises(ConfigError, match="local_path"):
        parse_config({**MINIMAL, "destination": {"type": "local", "remote_path": "/srv/b"}})
