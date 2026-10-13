"""Remembered remote-setup values and the on-the-spot field validation."""

from __future__ import annotations

import json
import os

import pytest

from btrfs_remote_backup.cli.main import (
    _apply_existing_setup_defaults,
    _complete_setup_inputs,
    build_parser,
)
from btrfs_remote_backup.core.setup_memory import (
    load_last_setup,
    memory_path,
    save_last_setup,
)
from btrfs_remote_backup.core.setup_validation import (
    host_problem,
    remote_path_problem,
    validate_access,
    validate_destination,
)

# ---- remembered values --------------------------------------------------


def test_memory_lives_in_the_user_config_dir(isolated_setup_memory):
    assert memory_path() == (
        isolated_setup_memory / ".config" / "btrfs-remote-backup" / "last-remote-setup.json"
    )


def test_memory_round_trip_keeps_only_known_fields():
    save_last_setup(
        {
            "host": "nas.lan",
            "port": "2222",
            "user": "btrfs-backup",
            "path": "/srv/backup",
            "key": "/var/lib/btrfs-remote-backup/ssh/id_ed25519",
            "admin_user": "alice",
            "admin_key": "/home/alice/.ssh/id_ed25519",
            "password": "secret",
            "passphrase": "secret",
        }
    )
    stored = json.loads(memory_path().read_text())
    assert "password" not in stored and "passphrase" not in stored
    assert os.stat(memory_path()).st_mode & 0o777 == 0o600
    assert load_last_setup() == {
        "host": "nas.lan",
        "port": 2222,
        "user": "btrfs-backup",
        "path": "/srv/backup",
        "key": "/var/lib/btrfs-remote-backup/ssh/id_ed25519",
        "admin_user": "alice",
        "admin_key": "/home/alice/.ssh/id_ed25519",
    }


def test_memory_merges_and_ignores_empty_values():
    save_last_setup({"host": "nas.lan", "admin_user": "alice"})
    save_last_setup({"host": "other.lan", "admin_user": None, "path": ""})
    assert load_last_setup() == {"host": "other.lan", "admin_user": "alice"}


def test_memory_failures_are_swallowed(tmp_path):
    broken = tmp_path / "file"
    broken.write_text("not json")
    assert load_last_setup(broken) == {}
    # The parent is a file: writing fails but must not raise.
    save_last_setup({"host": "nas.lan"}, broken / "memory.json")


# ---- CLI defaults -------------------------------------------------------


def test_cli_offers_remembered_values_as_defaults(monkeypatch, tmp_path):
    key = tmp_path / "admin_key"
    save_last_setup(
        {
            "host": "nas.lan",
            "port": 2222,
            "path": "/srv/backup",
            "admin_user": "alice",
            "admin_key": str(key),
        }
    )
    args = build_parser().parse_args(["setup"])
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    prompts: list[str] = []

    def answer(prompt=""):
        prompts.append(prompt)
        return ""

    monkeypatch.setattr("builtins.input", answer)
    seed = {"destination": {"type": "ssh", "host": "old.lan", "path": "/old"}}
    _apply_existing_setup_defaults(args, seed, load_last_setup())
    _complete_setup_inputs(args)

    assert args.host == "nas.lan", "remembered values win over the config file"
    assert args.port == 2222
    assert args.path == "/srv/backup"
    assert args.admin == "alice@nas.lan"
    assert args.admin_key == key
    assert any("[alice]" in prompt and "enter -" in prompt for prompt in prompts)


def test_cli_flags_win_over_remembered_values(monkeypatch):
    save_last_setup({"host": "nas.lan", "port": 2222})
    args = build_parser().parse_args(["setup", "--host", "flag.lan"])
    _apply_existing_setup_defaults(args, {}, load_last_setup())
    assert args.host == "flag.lan"
    assert args.port == 2222


def test_cli_dash_skips_the_remembered_admin(monkeypatch):
    save_last_setup({"host": "nas.lan", "admin_user": "alice"})
    args = build_parser().parse_args(["setup"])
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    answers = iter(["", "", "", "", "-", ""])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))
    _apply_existing_setup_defaults(args, {}, load_last_setup())
    _complete_setup_inputs(args)
    assert args.admin is None


def test_cli_remembered_values_do_not_turn_local_into_ssh():
    save_last_setup({"host": "nas.lan", "path": "/srv/backup"})
    args = build_parser().parse_args(["setup"])
    seed = {"destination": {"type": "local", "local_path": "/mnt/backup"}}
    _apply_existing_setup_defaults(args, seed, load_last_setup())
    assert args.type == "local"
    assert args.host is None
    assert args.path == "/mnt/backup"


def test_cli_setup_remembers_the_values_used(tmp_path, monkeypatch):
    from btrfs_remote_backup.cli.main import main

    config = tmp_path / "config.toml"
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    monkeypatch.setattr(
        "btrfs_remote_backup.core.setup.generate_ssh_key",
        lambda path: (path, "ssh-ed25519 AAAA test"),
    )
    monkeypatch.setattr(
        "btrfs_remote_backup.core.setup.detect_subvolumes", lambda: ([], [])
    )
    assert (
        main(
            [
                "-c",
                str(config),
                "setup",
                "--type",
                "ssh",
                "--host",
                "nas.lan",
                "--path",
                "/srv/backup",
                "--key",
                str(tmp_path / "id"),
                "--no-first-backup",
            ]
        )
        == 0
    )
    remembered = load_last_setup()
    assert remembered["host"] == "nas.lan"
    assert remembered["path"] == "/srv/backup"
    assert "admin_user" not in remembered


# ---- validation ---------------------------------------------------------


@pytest.mark.parametrize(
    "host",
    ["nas.lan", "nas", "192.168.1.10", "backup-1.example.org."],
)
def test_valid_hosts(host):
    assert host_problem(host) is None


@pytest.mark.parametrize(
    "host",
    [
        "",
        "nas lan",
        "ssh://nas.lan",
        "root@nas.lan",
        "nas.lan:22",
        "nas.lan/backup",
        "-nas.lan",
        "nas_.lan!",
        "backup.example.net",
        "a" * 64 + ".lan",
        "fe80::1",
        "[2001:db8::1]",
    ],
)
def test_invalid_hosts(host):
    assert host_problem(host)


@pytest.mark.parametrize("path", ["", "relative/path", "/", "/srv/../etc", "/srv/a\nb"])
def test_invalid_remote_paths(path):
    assert remote_path_problem(path)


def test_destination_page_requires_the_canonical_backup_user():
    values = {"host": "nas.lan", "user": "btrfs-backup", "path": "/srv/backup"}
    assert validate_destination(values) == {}
    assert set(validate_destination({**values, "user": "backup"})) == {"user"}
    assert set(validate_destination({**values, "user": ""})) == {"user"}
    assert set(validate_destination({"host": "", "user": "", "path": ""})) == {
        "host",
        "user",
        "path",
    }


def _key(path, mode=0o600):
    path.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n")
    path.chmod(mode)
    return path


def test_access_page_accepts_a_missing_runtime_key_below_missing_dirs(tmp_path):
    admin = _key(tmp_path / "id_ed25519")
    values = {
        "admin_user": "alice",
        "admin_key": str(admin),
        "key": str(tmp_path / "var" / "lib" / "brb" / "ssh" / "id_ed25519"),
    }
    assert validate_access(values) == {}


def test_access_page_problems(tmp_path):
    admin = _key(tmp_path / "id_ed25519")
    (tmp_path / "id_ed25519.pub").write_text("ssh-ed25519 AAAA\n")
    loose = _key(tmp_path / "loose", 0o644)
    runtime = _key(tmp_path / "runtime")
    base = {"admin_user": "alice", "admin_key": str(admin), "key": str(tmp_path / "new")}

    def fields(**overrides):
        return set(validate_access({**base, **overrides}))

    assert fields(admin_user="") == {"admin_user"}
    assert fields(admin_user="alice@nas") == {"admin_user"}
    assert fields(admin_user="Alice Smith") == {"admin_user"}
    assert fields(admin_key=str(tmp_path / "missing")) == {"admin_key"}
    assert fields(admin_key=str(tmp_path)) == {"admin_key"}
    assert fields(admin_key=str(tmp_path / "id_ed25519.pub")) == {"admin_key"}
    assert fields(admin_key=str(loose)) == {"admin_key"}
    assert fields(admin_key="relative/key") == {"admin_key"}
    assert fields(key="") == {"key"}
    assert fields(key=str(tmp_path / "new.pub")) == {"key"}
    assert fields(key=str(tmp_path)) == {"key"}
    assert fields(key=str(runtime)) == {"key"}, "existing key without .pub"
    assert fields(key=str(admin)) == {"key"}, "runtime key must not be the admin key"
    assert fields(key=str(admin / "sub" / "key")) == {"key"}, "ancestor is a file"
