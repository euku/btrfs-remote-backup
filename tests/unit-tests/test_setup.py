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
    forced = 'command="/usr/bin/sudo -n /usr/local/libexec/btrfs-remote-backup-receiver --stdio"'
    assert forced in line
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


# ---- guessed setup values ----------------------------------------------


def test_guess_private_key_prefers_first_existing_identity(tmp_path, monkeypatch):
    from btrfs_remote_backup.core.setup import guess_private_key

    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    (ssh / "id_rsa").write_text("private")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("SUDO_USER", raising=False)

    assert guess_private_key() == ssh / "id_rsa"


def test_guess_private_key_falls_back_to_conventional_path(tmp_path, monkeypatch):
    from btrfs_remote_backup.core.setup import guess_private_key

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("SUDO_USER", raising=False)

    assert guess_private_key() == tmp_path / ".ssh" / "id_ed25519"


def test_guess_private_key_sees_sudo_users_home(tmp_path, monkeypatch):
    import pwd

    from btrfs_remote_backup.core.setup import guess_private_key

    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    (ssh / "id_ed25519").write_text("private")
    monkeypatch.setenv("HOME", str(tmp_path / "root-home"))
    monkeypatch.setenv("SUDO_USER", "alice")
    monkeypatch.setattr(
        pwd, "getpwnam", lambda name: type("pw", (), {"pw_dir": str(tmp_path)})(), raising=False
    )

    assert guess_private_key() == ssh / "id_ed25519"


def test_guess_admin_target_uses_sudo_user(monkeypatch):
    import getpass

    from btrfs_remote_backup.core.setup import guess_admin_target

    monkeypatch.setenv("SUDO_USER", "alice")
    monkeypatch.setattr(getpass, "getuser", lambda: "root")
    assert guess_admin_target("backup.example") == "alice@backup.example"
    assert guess_admin_target() == "alice@<host>"


# ---- guided remote setup (shared by CLI setup and the GUI wizard) --------

RETENTION = {
    "keep_all_hours": 24,
    "keep_hourly": 48,
    "keep_daily": 14,
    "keep_weekly": 8,
    "keep_monthly": 12,
    "keep_yearly": 3,
}


def _ssh_destination(tmp_path):
    from btrfs_remote_backup.config import Destination

    return Destination(
        type="ssh",
        path=Path("/mnt/backup-disk/btrfs-remote-backup"),
        host="backup.example",
        port=2222,
        user="btrfs-backup",
        key=tmp_path / "id_ed25519",
        known_hosts=tmp_path / "known_hosts",
    )


def test_run_remote_setup_returns_the_values_that_worked(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from btrfs_remote_backup.core.remote_provision import run_remote_setup

    provisioned = {}

    def fake_provision(**kwargs):
        provisioned.update(kwargs)

    verified = []

    def fake_verify(destination):
        verified.append(destination)
        return []

    written = {}

    def fake_write(path_str, content):
        written[path_str] = content

    monkeypatch.setattr(
        "btrfs_remote_backup.core.remote_provision.subprocess.run",
        lambda *a, **k: SimpleNamespace(
            returncode=0,
            stdout="backup.example ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEk=\n",
            stderr="",
        ),
    )

    destination = _ssh_destination(tmp_path)
    result = run_remote_setup(
        admin="root@backup.example",
        admin_key=tmp_path / "personal_key",
        destination=destination,
        public_key=tmp_path / "id_ed25519.pub",
        retention=RETENTION,
        provision=fake_provision,
        verify=fake_verify,
        write_file=fake_write,
    )

    assert provisioned["admin"] == "root@backup.example"
    assert provisioned["ssh_key"] == tmp_path / "personal_key"
    assert provisioned["retention"] == RETENTION
    assert verified == [destination]
    assert result.destination["host"] == "backup.example"
    assert result.destination["port"] == 2222
    assert result.destination["user"] == "btrfs-backup"
    assert result.destination["path"] == "/mnt/backup-disk/btrfs-remote-backup"
    assert result.destination["key"] == str(tmp_path / "id_ed25519")
    assert any("pinned" in message for message in result.messages)
    assert "ssh-ed25519" in written[str(tmp_path / "known_hosts")]
    assert result.warnings == ()


def test_run_remote_setup_reports_verify_failure_as_error(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from btrfs_remote_backup.core.remote_provision import run_remote_setup

    # Host-key pinning runs ssh-keyscan; keep the test off the network.
    monkeypatch.setattr(
        "btrfs_remote_backup.core.remote_provision.subprocess.run",
        lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr="offline"),
    )

    def fake_provision(**kwargs):
        del kwargs

    def failing_verify(destination):
        del destination
        raise RuntimeError("receiver handshake failed")

    result = run_remote_setup(
        admin="root@backup.example",
        admin_key=None,
        destination=_ssh_destination(tmp_path),
        public_key=tmp_path / "id_ed25519.pub",
        retention=RETENTION,
        provision=fake_provision,
        verify=failing_verify,
    )

    assert result.destination["host"] == "backup.example"
    assert any("receiver handshake failed" in error for error in result.errors)
    assert not any("receiver handshake failed" in w for w in result.warnings)
    assert any("installed" in message for message in result.messages)


def test_run_remote_setup_rejects_local_destination(tmp_path):
    import pytest

    from btrfs_remote_backup.config import Destination
    from btrfs_remote_backup.core.remote_provision import run_remote_setup
    from btrfs_remote_backup.errors import ConfigError

    with pytest.raises(ConfigError):
        run_remote_setup(
            admin="root@backup.example",
            admin_key=None,
            destination=Destination(type="local", path=tmp_path),
            public_key=tmp_path / "id_ed25519.pub",
            retention=RETENTION,
        )


def test_pin_host_key_warns_when_keyscan_finds_nothing(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from btrfs_remote_backup.core.remote_provision import pin_host_key

    monkeypatch.setattr(
        "btrfs_remote_backup.core.remote_provision.subprocess.run",
        lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr="no route"),
    )
    warnings, fingerprint = pin_host_key(
        "backup.example", 22, tmp_path / "known_hosts", write_file=lambda p, c: None
    )
    assert fingerprint is None
    assert any("no host key" in warning for warning in warnings)


def test_config_to_dict_round_trips_through_render(tmp_path):
    from btrfs_remote_backup.config import load_config
    from btrfs_remote_backup.core.setup import config_to_dict, parse_config, render_config_toml

    data = {
        "version": 2,
        "schedule": {
            "mode": "custom",
            "custom": "*-*-* 02:00:00",
            "on_ac_only": False,
            "require_network": "HomeNet",
            "skip_if_metered": False,
        },
        "sources": [
            {
                "subvolume": str(tmp_path / "home"),
                "name": "home",
                "enabled": True,
                "exclude": ["/home/cache"],
            }
        ],
        "destination": {
            "type": "ssh",
            "remote_path": "/mnt/backups",
            "local_path": "/mnt/usb",
            "host": "backup.example.com",
            "port": 2222,
            "user": "backup",
            "key": "/var/lib/key",
            "known_hosts": "/var/lib/known_hosts",
            "bandwidth_limit_kbps": 512,
            "compression": "zstd",
        },
        "retention": {"remote": dict(RETENTION), "local": {"keep_snapshots": 4}},
        "behaviour": {"allow_full_send": "always", "notify": "all"},
        "paths": {
            "snapshot_base": str(tmp_path / "snaps"),
            "state": str(tmp_path / "state.db"),
            "lock": str(tmp_path / "run.lock"),
        },
    }
    config = parse_config(data)
    rebuilt = config_to_dict(config)
    assert rebuilt["schedule"]["mode"] == "custom"
    assert rebuilt["schedule"]["require_network"] == "HomeNet"
    assert rebuilt["sources"][0]["exclude"] == ["/home/cache"]
    assert rebuilt["destination"]["host"] == "backup.example.com"
    assert rebuilt["destination"]["port"] == 2222
    assert rebuilt["destination"]["path"] == "/mnt/backups"
    assert rebuilt["destination"]["other_path"] == "/mnt/usb"
    assert rebuilt["destination"]["compression"] == "zstd"
    assert rebuilt["retention"]["keep_daily"] == 14
    assert rebuilt["local_retention"]["keep_snapshots"] == 4
    assert rebuilt["behaviour"]["allow_full_send"] == "always"
    assert rebuilt["paths"]["snapshot_base"] == str(tmp_path / "snaps")
    # Rendering the rebuilt mapping and loading it back yields the same
    # effective configuration -- nothing is lost on the way.
    round_trip = tmp_path / "round-trip.toml"
    round_trip.write_text(render_config_toml(rebuilt))
    again = load_config(round_trip)
    assert again == config


# ---- SSH key material -----------------------------------------------------


def test_generate_ssh_key_reuses_existing_key_without_chmod(tmp_path, monkeypatch):
    from btrfs_remote_backup.core.setup import generate_ssh_key

    key = tmp_path / "id_ed25519"
    key.write_text("private")
    key.chmod(0o600)
    pub = tmp_path / "id_ed25519.pub"
    pub.write_text("ssh-ed25519 AAAA\n")
    pub.chmod(0o644)

    def no_chmod(self, mode):
        raise AssertionError("chmod must be skipped when the modes are already correct")

    monkeypatch.setattr(Path, "chmod", no_chmod)
    path, public = generate_ssh_key(key)
    assert path == key
    assert public == "ssh-ed25519 AAAA"


def test_generate_ssh_key_reports_chmod_failure(tmp_path, monkeypatch):
    import pytest

    from btrfs_remote_backup.core.setup import generate_ssh_key
    from btrfs_remote_backup.errors import BtrfsRemoteBackupError

    key = tmp_path / "id_ed25519"
    key.write_text("private")
    key.chmod(0o644)  # wrong mode for a private key
    pub = tmp_path / "id_ed25519.pub"
    pub.write_text("ssh-ed25519 AAAA\n")
    pub.chmod(0o644)

    def deny(self, mode):
        raise PermissionError("Operation not permitted")

    monkeypatch.setattr(Path, "chmod", deny)
    with pytest.raises(BtrfsRemoteBackupError, match="could not secure SSH key permissions"):
        generate_ssh_key(key)


# ---- provisioning subprocess diagnostics ----------------------------------


def test_provision_remote_reports_subprocess_diagnostics(tmp_path, monkeypatch):
    import subprocess as sp

    import pytest

    from btrfs_remote_backup.config import Destination
    from btrfs_remote_backup.core.remote_provision import provision_remote
    from btrfs_remote_backup.errors import BtrfsRemoteBackupError

    monkeypatch.setattr(
        "btrfs_remote_backup.core.remote_provision.subprocess.run",
        lambda cmd, **kwargs: sp.CompletedProcess(
            cmd,
            255,
            stdout="",
            stderr="ssh: Could not resolve hostname backup.example.net",
        ),
    )
    destination = Destination(
        type="ssh",
        path=Path("/mnt/backup"),
        host="backup.example.net",
        port=22022,
        user="btrfs-backup",
    )
    pub = tmp_path / "receiver.pub"
    pub.write_text("ssh-ed25519 AAAA")
    setup_script = tmp_path / "setup-remote.sh"
    setup_script.write_text("#!/bin/bash\n")
    receiver = tmp_path / "receiver"
    receiver.write_text("#!/bin/bash\n")

    with pytest.raises(BtrfsRemoteBackupError) as excinfo:
        provision_remote(
            admin="root@backup.example.net",
            destination=destination,
            public_key=pub,
            retention={
                "keep_all_hours": 1,
                "keep_hourly": 1,
                "keep_daily": 1,
                "keep_weekly": 1,
                "keep_monthly": 1,
                "keep_yearly": 1,
            },
            setup_script=setup_script,
            receiver_script=receiver,
        )
    message = str(excinfo.value)
    assert "exit 255" in message
    assert "Could not resolve hostname backup.example.net" in message


# ---- remote provisioning preflight ---------------------------------------


def _provision_inputs(tmp_path):
    """Shared fixtures for provision_remote: destination, scripts, key."""
    from btrfs_remote_backup.config import Destination

    pub = tmp_path / "receiver.pub"
    pub.write_text("ssh-ed25519 AAAA")
    setup_script = tmp_path / "setup-remote.sh"
    setup_script.write_text("#!/bin/bash\n")
    receiver = tmp_path / "receiver"
    receiver.write_text("#!/bin/bash\n")
    destination = Destination(
        type="ssh",
        path=Path("/mnt/backup-disk/btrfs-remote-backup"),
        host="backup.example.net",
        port=22022,
        user="btrfs-backup",
    )
    retention = {
        "keep_all_hours": 1,
        "keep_hourly": 1,
        "keep_daily": 1,
        "keep_weekly": 1,
        "keep_monthly": 1,
        "keep_yearly": 1,
    }
    return destination, pub, setup_script, receiver, retention


def _scripted_run(script):
    """subprocess.run stand-in: ``script`` maps a needle to (rc, out, err)."""
    import subprocess as sp

    calls = []

    def fake_run(cmd, **kwargs):
        joined = " ".join(cmd)
        calls.append(joined)
        for needle, (rc, out, err) in script:
            if needle in joined:
                return sp.CompletedProcess(cmd, rc, stdout=out, stderr=err)
        return sp.CompletedProcess(cmd, 0, stdout="", stderr="")

    return fake_run, calls


def test_provision_preflights_and_runs_setup_with_sudo(tmp_path, monkeypatch):
    from btrfs_remote_backup.core.remote_provision import provision_remote

    destination, pub, setup_script, receiver, retention = _provision_inputs(tmp_path)
    fake_run, calls = _scripted_run([("id -u", (0, "1000\n", ""))])
    monkeypatch.setattr(
        "btrfs_remote_backup.core.remote_provision.subprocess.run", fake_run
    )

    provision_remote(
        admin="eugo@backup.example.net",
        destination=destination,
        public_key=pub,
        retention=retention,
        setup_script=setup_script,
        receiver_script=receiver,
    )

    assert any("id -u" in call for call in calls)
    assert any("sudo -n true" in call for call in calls)
    setup_call = next(
        call for call in calls if "setup-remote.sh" in call and call.startswith("ssh")
    )
    assert "sudo -n bash" in setup_call, "the installer must run with root"
    assert calls.index(setup_call) > calls.index(
        next(c for c in calls if "test -d" in c)
    ), "the remote path check must run before the installer"


def test_provision_runs_setup_directly_for_root_admin(tmp_path, monkeypatch):
    from btrfs_remote_backup.core.remote_provision import provision_remote

    destination, pub, setup_script, receiver, retention = _provision_inputs(tmp_path)
    fake_run, calls = _scripted_run([("id -u", (0, "0\n", ""))])
    monkeypatch.setattr(
        "btrfs_remote_backup.core.remote_provision.subprocess.run", fake_run
    )

    provision_remote(
        admin="root@backup.example.net",
        destination=destination,
        public_key=pub,
        retention=retention,
        setup_script=setup_script,
        receiver_script=receiver,
    )

    assert not any("sudo -n true" in call for call in calls)
    setup_call = next(
        call for call in calls if "setup-remote.sh" in call and call.startswith("ssh")
    )
    assert "sudo -n" not in setup_call
    assert "bash" in setup_call


def test_provision_preflight_reports_missing_remote_path(tmp_path, monkeypatch):
    import pytest

    from btrfs_remote_backup.core.remote_provision import provision_remote
    from btrfs_remote_backup.errors import BtrfsRemoteBackupError

    destination, pub, setup_script, receiver, retention = _provision_inputs(tmp_path)
    fake_run, calls = _scripted_run(
        [
            ("id -u", (0, "1000\n", "")),
            (
                "test -d",
                (
                    1,
                    "",
                    "error: remote destination parent does not exist: /mnt/backup-disk",
                ),
            ),
        ]
    )
    monkeypatch.setattr(
        "btrfs_remote_backup.core.remote_provision.subprocess.run", fake_run
    )

    with pytest.raises(BtrfsRemoteBackupError) as excinfo:
        provision_remote(
            admin="eugo@backup.example.net",
            destination=destination,
            public_key=pub,
            retention=retention,
            setup_script=setup_script,
            receiver_script=receiver,
        )
    message = str(excinfo.value)
    assert "setup-remote.sh" not in message
    assert not any("setup-remote.sh --path" in call for call in calls), "must fail early"
    assert (
        "ROOT CAUSE: error: remote destination parent does not exist: /mnt/backup-disk"
        in message
    )
    assert "create or mount the backup disk at /mnt/backup-disk" in message


def test_provision_rejects_missing_and_open_key_files(tmp_path, monkeypatch):
    import pytest

    from btrfs_remote_backup.core.remote_provision import provision_remote
    from btrfs_remote_backup.errors import ConfigError

    destination, pub, setup_script, receiver, retention = _provision_inputs(tmp_path)
    monkeypatch.setattr(
        "btrfs_remote_backup.core.remote_provision.subprocess.run",
        lambda *args, **kwargs: pytest.fail("no ssh must run for an invalid key"),
    )

    with pytest.raises(ConfigError, match="does not exist"):
        provision_remote(
            admin="eugo@backup.example.net",
            destination=destination,
            public_key=pub,
            retention=retention,
            ssh_key=tmp_path / "missing_key",
            setup_script=setup_script,
            receiver_script=receiver,
        )

    key = tmp_path / "id_rsa"
    key.write_text("private")
    key.chmod(0o644)  # readable by group/others -- ssh refuses such keys
    with pytest.raises(ConfigError, match="chmod 600"):
        provision_remote(
            admin="eugo@backup.example.net",
            destination=destination,
            public_key=pub,
            retention=retention,
            ssh_key=key,
            setup_script=setup_script,
            receiver_script=receiver,
        )


def test_provision_leads_with_the_root_cause(tmp_path, monkeypatch):
    import pytest

    from btrfs_remote_backup.core.remote_provision import provision_remote
    from btrfs_remote_backup.errors import BtrfsRemoteBackupError

    destination, pub, setup_script, receiver, retention = _provision_inputs(tmp_path)
    fake_run, _calls = _scripted_run(
        [
            ("id -u", (0, "1000\n", "")),
            (
                "--path /mnt/backup-disk/btrfs-remote-backup",
                (1, "step one ok", "error: run as root on the destination"),
            ),
        ]
    )
    monkeypatch.setattr(
        "btrfs_remote_backup.core.remote_provision.subprocess.run", fake_run
    )

    with pytest.raises(BtrfsRemoteBackupError) as excinfo:
        provision_remote(
            admin="eugo@backup.example.net",
            destination=destination,
            public_key=pub,
            retention=retention,
            setup_script=setup_script,
            receiver_script=receiver,
        )
    lines = str(excinfo.value).splitlines()
    assert lines[0] == "ROOT CAUSE: error: run as root on the destination"
    assert "remote setup command failed (exit 1)" in lines[1]
    assert any("step one ok" in line for line in lines)
