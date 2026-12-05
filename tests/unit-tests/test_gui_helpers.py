"""Qt-free helpers used by the GUI windows."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest

from btrfs_remote_backup.gui.history import format_run, status_icon, status_severity
from btrfs_remote_backup.gui.restore_browser import (
    COLUMN_MODIFIED,
    COLUMN_NAME,
    COLUMN_SIZE,
    can_preview,
    entry_icon_name,
    format_entry_modified,
    format_entry_size,
    format_snapshot_label,
    is_missing_folder,
    locate_in_sources,
    new_preview_dir,
    next_sort,
    parent_path,
    preview_root,
    prune_previews,
    restore_location,
    sort_entries,
)
from btrfs_remote_backup.gui.settings import describe_config, schedule_index

NOW = datetime(2026, 9, 5, 12, 0, 0)


# ---- restore browser ----------------------------------------------------


def test_snapshot_label_today():
    label = format_snapshot_label((NOW - timedelta(hours=2)).isoformat(), NOW)
    assert label == "Today, 10:00"


def test_snapshot_label_yesterday():
    label = format_snapshot_label((NOW - timedelta(days=1)).isoformat(), NOW)
    assert label.startswith("Yesterday, ")


def test_snapshot_label_older_uses_full_date():
    label = format_snapshot_label(datetime(2026, 8, 20, 22, 41).isoformat(), NOW)
    assert "Aug 2026" in label


def test_snapshot_label_passes_through_garbage():
    assert format_snapshot_label("not-a-date", NOW) == "not-a-date"


def test_entry_modified_is_written_like_the_snapshot_list():
    modified = datetime(2026, 8, 20, 22, 41, 7, 512000).isoformat()
    entry = {"type": "file", "modified": modified}
    assert format_entry_modified(entry, NOW) == format_snapshot_label(modified, NOW)
    assert format_entry_modified(
        {"modified": (NOW - timedelta(hours=1)).isoformat()}, NOW
    ) == "Today, 11:00"


def test_entry_without_modified_time_is_blank():
    assert format_entry_modified({"type": "file"}, NOW) == ""


@pytest.mark.parametrize(
    "kind,icon", [("dir", "folder"), ("link", "inode-symlink"), ("file", ""), ("", "")]
)
def test_entry_icon_name(kind, icon):
    assert entry_icon_name({"type": kind}) == icon


def test_entries_sort_directories_first_then_case_insensitively():
    entries = [
        {"name": "zebra.txt", "type": "file"},
        {"name": "Apple", "type": "dir"},
        {"name": "banana.txt", "type": "file"},
        {"name": "cherry", "type": "dir"},
    ]
    assert [e["name"] for e in sort_entries(entries)] == [
        "Apple",
        "cherry",
        "banana.txt",
        "zebra.txt",
    ]


_LISTING = [
    {"name": "b.txt", "type": "file", "size": "900", "modified": "2026-09-05T12:00:00"},
    {"name": "A.txt", "type": "file", "size": "1536", "modified": "2026-09-01T08:00:00"},
    {"name": "c.txt", "type": "file", "size": "20", "modified": "2026-09-07T09:30:00"},
    {"name": "zdir", "type": "dir", "size": "4096", "modified": "2026-09-02T00:00:00"},
    {"name": "Adir", "type": "dir", "size": "4096", "modified": "2026-09-08T00:00:00"},
]


@pytest.mark.parametrize(
    "sort,names",
    [
        (None, ["Adir", "zdir", "A.txt", "b.txt", "c.txt"]),
        ((COLUMN_NAME, False), ["Adir", "zdir", "A.txt", "b.txt", "c.txt"]),
        ((COLUMN_NAME, True), ["zdir", "Adir", "c.txt", "b.txt", "A.txt"]),
        # By number, not by the shown text ("1.5 KB" < "900 B" as strings).
        ((COLUMN_SIZE, False), ["Adir", "zdir", "c.txt", "b.txt", "A.txt"]),
        ((COLUMN_SIZE, True), ["zdir", "Adir", "A.txt", "b.txt", "c.txt"]),
        ((COLUMN_MODIFIED, False), ["zdir", "Adir", "A.txt", "b.txt", "c.txt"]),
        ((COLUMN_MODIFIED, True), ["Adir", "zdir", "c.txt", "b.txt", "A.txt"]),
    ],
)
def test_entries_sort_by_column_with_folders_first(sort, names):
    assert [e["name"] for e in sort_entries(_LISTING, sort)] == names


def test_entries_with_bad_size_or_time_still_sort():
    entries = [
        {"name": "b", "type": "file", "size": "x", "modified": "never"},
        {"name": "a", "type": "file", "size": "5", "modified": "2026-09-01T00:00:00"},
    ]
    assert [e["name"] for e in sort_entries(entries, (COLUMN_SIZE, False))] == ["b", "a"]
    assert [e["name"] for e in sort_entries(entries, (COLUMN_MODIFIED, False))] == ["b", "a"]


def test_header_clicks_cycle_ascending_descending_default():
    state = next_sort(None, COLUMN_SIZE)
    assert state == (COLUMN_SIZE, False)
    state = next_sort(state, COLUMN_SIZE)
    assert state == (COLUMN_SIZE, True)
    assert next_sort(state, COLUMN_SIZE) is None


def test_header_click_on_another_column_starts_ascending():
    assert next_sort((COLUMN_SIZE, True), COLUMN_NAME) == (COLUMN_NAME, False)
    assert next_sort((COLUMN_SIZE, False), COLUMN_MODIFIED) == (COLUMN_MODIFIED, False)


@pytest.mark.parametrize(
    "selection,allowed",
    [
        ([], False),
        ([{"type": "file"}], True),
        ([{"type": "dir"}], False),
        ([{"type": "link"}], False),
        ([{"type": "file"}, {"type": "file"}], False),
    ],
)
def test_preview_needs_exactly_one_file(selection, allowed):
    assert can_preview(selection) is allowed


def test_preview_root_follows_xdg_cache_home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    assert preview_root() == tmp_path / "cache" / "btrfs-remote-backup" / "preview"


def test_preview_root_is_not_below_tmp(monkeypatch):
    # The daemon writes the copy and has a private /tmp.
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    assert preview_root() == Path.home() / ".cache" / "btrfs-remote-backup" / "preview"


def test_preview_dirs_are_fresh_and_private(tmp_path):
    first = new_preview_dir(tmp_path / "preview")
    second = new_preview_dir(tmp_path / "preview")
    assert first != second
    assert first.parent == tmp_path / "preview"
    assert first.stat().st_mode & 0o777 == 0o700


def test_old_previews_are_pruned_and_recent_ones_kept(tmp_path):
    import os

    root = tmp_path / "preview"
    old, recent = new_preview_dir(root), new_preview_dir(root)
    (old / "report.txt").write_text("old")
    now = datetime(2026, 9, 10, 12, 0)
    os.utime(old, (now.timestamp() - 2 * 86400,) * 2)
    os.utime(recent, (now.timestamp() - 3600,) * 2)
    prune_previews(root, now=now)
    assert not old.exists()
    assert recent.exists()


def test_pruning_a_missing_preview_root_does_nothing(tmp_path):
    prune_previews(tmp_path / "absent")


def test_directory_size_is_blank():
    assert format_entry_size({"type": "dir", "size": "4096"}) == ""


def test_file_size_is_humanized():
    assert format_entry_size({"type": "file", "size": str(1536)}) == "1.5 KB"


def test_bad_size_is_blank():
    assert format_entry_size({"type": "file", "size": "huge"}) == ""


@pytest.mark.parametrize(
    "path,expected",
    [
        ("", ""),
        ("Documents", ""),
        ("Documents/notes", "Documents"),
        ("a/b/c", "a/b"),
        ("/Documents/notes", "Documents"),
    ],
)
def test_parent_path(path, expected):
    assert parent_path(path) == expected


@pytest.mark.parametrize(
    "path, expected",
    [
        ("/home/alice/docs/a.txt", ("home", "alice/docs/a.txt")),
        ("/home", ("home", "")),
        ("/srv/data", ("data", "")),
        ("/srv/data/x/y", ("data", "x/y")),
        # The nested subvolume is a source of its own and wins.
        ("/home/alice/vm/disk.img", ("vm", "disk.img")),
        # Compared by component: /srv/data is no prefix of /srv/database.
        ("/srv/database/x", None),
        ("/etc/fstab", None),
    ],
)
def test_locate_in_sources(path, expected):
    sources = [("home", "/home"), ("vm", "/home/alice/vm"), ("data", "/srv/data")]
    assert locate_in_sources(path, sources) == expected


@pytest.mark.parametrize(
    "message, missing",
    [
        ("not a directory inside the snapshot: docs/new", True),
        ("cannot list docs/new in snapshot 2026-09-05_12-00-00: path not found in snapshot",
         True),
        # Walking up would ask polkit (or wait for SSH) once per folder.
        ("Not authorized", False),
        ("cannot list docs in snapshot 2026-09-05_12-00-00: ssh: connect timed out", False),
        ("path escapes the snapshot: ../x", False),
    ],
)
def test_is_missing_folder(message, missing):
    assert is_missing_folder(Exception(message)) is missing


def test_restore_location_of_a_file_selects_it_in_its_folder(tmp_path):
    (tmp_path / "live" / "docs").mkdir(parents=True)
    (tmp_path / "live" / "docs" / "a.txt").write_text("x")
    sources = [("live", tmp_path / "live")]
    assert restore_location(tmp_path / "live" / "docs" / "a.txt", sources) == (
        "live", "docs", "a.txt"
    )
    assert restore_location(tmp_path / "live" / "a.txt", sources) == ("live", "", "a.txt")


def test_restore_location_of_a_folder_opens_it(tmp_path):
    (tmp_path / "live" / "docs").mkdir(parents=True)
    sources = [("live", tmp_path / "live")]
    assert restore_location(tmp_path / "live" / "docs", sources) == ("live", "docs", "")
    assert restore_location(tmp_path / "live", sources) == ("live", "", "")


def test_restore_location_resolves_symlinked_folders_but_not_the_entry(tmp_path):
    live = tmp_path / "live"
    (live / "docs").mkdir(parents=True)
    (live / "docs" / "a.txt").write_text("x")
    (tmp_path / "shortcut").symlink_to(live / "docs")
    (live / "link").symlink_to(tmp_path / "elsewhere")
    # The source itself configured through a symlink.
    (tmp_path / "alias").symlink_to(live)
    sources = [("live", tmp_path / "alias")]
    assert restore_location(tmp_path / "shortcut" / "a.txt", sources) == (
        "live", "docs", "a.txt"
    )
    # A symlink is backed up as a link: it is selected, not followed.
    assert restore_location(live / "link", sources) == ("live", "", "link")


def test_restore_location_outside_every_source(tmp_path):
    (tmp_path / "live").mkdir()
    (tmp_path / "other").mkdir()
    assert restore_location(tmp_path / "other", [("live", tmp_path / "live")]) is None
    assert restore_location(tmp_path / "live-2", [("live", tmp_path / "live")]) is None


# ---- history ------------------------------------------------------------


def test_status_icons_are_theme_names():
    assert status_icon("success") == "dialog-ok"
    assert status_icon("failed") == "dialog-error"
    assert status_icon("needs-full-send") == "dialog-warning"
    assert status_icon("unknown-status") == "dialog-information"


def test_status_severity_grades_every_run_status():
    assert status_severity("success") == "success"
    assert status_severity("failed") == "error"
    for status in ("needs-full-send", "cancelled", "interrupted"):
        assert status_severity(status) == "warning"
    assert status_severity("running") == "running"
    assert status_severity("something-new") == "info"


def test_status_icon_uses_stored_status_not_translated_text():
    # Regression: the window looked the icon up by the translated column
    # text, so in German every row fell back to the information icon.
    from btrfs_remote_backup.i18n import setup_i18n

    setup_i18n("de")
    run = {"status": "success", "started": "2026-10-14T10:00:00", "source": "root"}
    shown = format_run(run)[2]
    assert shown != "success"
    assert status_icon(shown) == "dialog-information"
    assert status_icon(run["status"]) == "dialog-ok"


def test_format_run_columns():
    when, source, status, size, took, detail = format_run(
        {
            "started": "2026-09-05T12:00:00",
            "finished": "2026-09-05T13:02:03",
            "source": "home",
            "status": "success",
            "strategy": "incremental",
            "snapshot": "2026-09-05_12-00-00",
            "bytes_sent": str(3 * 1024 * 1024),
        }
    )
    assert when == "2026-09-05 12:00:00"
    assert source == "home"
    assert status == "success"
    assert size == "3.0 MB"
    assert took == "1:02:03"
    assert "incremental" in detail


def test_format_run_unknown_size_and_running_duration():
    _when, _source, _status, size, took, _detail = format_run(
        {"started": "2026-09-05T12:00:00", "finished": "", "bytes_sent": "", "status": "running"}
    )
    assert (size, took) == ("—", "—")


def test_format_run_hides_duration_of_interrupted_run():
    run = {
        "started": "2026-09-05T12:00:00",
        "finished": "2026-09-05T18:00:00",
        "status": "interrupted",
    }
    assert format_run(run)[4] == "—"


def test_format_run_prefers_error_message():
    _when, _source, _status, _size, _took, detail = format_run(
        {
            "started": "2026-09-05T12:00:00",
            "source": "home",
            "status": "failed",
            "message": "transfer aborted\nsecond line",
        }
    )
    assert detail == "transfer aborted"


def test_format_run_tolerates_missing_fields():
    assert format_run({}) == ("", "", "", "—", "—", "")


# ---- settings -----------------------------------------------------------


@pytest.mark.parametrize(
    "mode,index", [("hourly", 0), ("daily", 1), ("manual", 2), ("custom", 3)]
)
def test_schedule_index(mode, index):
    assert schedule_index(mode) == index


def test_describe_config_rows():
    rows = dict(
        describe_config(
            {
                "destination": "ssh:/mnt/backup-disk/backup",
                "host": "backup.example.net",
                "snapshot_base": "/mnt/btrfs_snapshots",
                "allow_full_send": "ask",
                "notify": "errors",
            }
        )
    )
    assert rows["Destination"] == "ssh:/mnt/backup-disk/backup"
    assert rows["Host"] == "backup.example.net"


def test_describe_config_shows_dash_for_local():
    rows = dict(describe_config({"destination": "local:/mnt/backup", "host": ""}))
    assert rows["Host"] == "—"


# ---- wifi SSID listing (settings window) --------------------------------


def _run_result(stdout="", returncode=0):
    from types import SimpleNamespace

    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")


def test_list_wifi_ssids_scans_and_finds_networks_on_the_first_try():
    from btrfs_remote_backup.gui.settings import list_wifi_ssids

    list_calls = {"n": 0}
    commands = []
    sleeps = []

    def fake_run(cmd, **kwargs):
        del kwargs
        commands.append(list(cmd))
        if "rescan" in cmd:
            return _run_result()
        list_calls["n"] += 1
        if list_calls["n"] > 1:  # only the post-rescan poll sees networks
            return _run_result("CafeWifi\nHomeNet\nHomeNet\n")
        return _run_result("")

    ssids = list_wifi_ssids(run=fake_run, sleep=sleeps.append)

    assert ssids == ["CafeWifi", "HomeNet"]
    assert any("rescan" in cmd for cmd in commands), "a cold cache must trigger a scan"
    assert sleeps, "the cached list must be polled after the scan"


def test_list_wifi_ssids_uses_cached_results_without_rescan():
    from btrfs_remote_backup.gui.settings import list_wifi_ssids

    commands = []

    def fake_run(cmd, **kwargs):
        del kwargs
        commands.append(list(cmd))
        return _run_result("HomeNet\n")

    ssids = list_wifi_ssids(run=fake_run, sleep=lambda _s: None)

    assert ssids == ["HomeNet"]
    assert not any("rescan" in cmd for cmd in commands)


def test_list_wifi_ssids_degrades_to_empty_list_on_errors():
    from btrfs_remote_backup.gui.settings import list_wifi_ssids

    def fake_run(cmd, **kwargs):
        del cmd, kwargs
        raise FileNotFoundError("nmcli")

    assert list_wifi_ssids(run=fake_run, sleep=lambda _s: None) == []


# ---- remote setup helpers -----------------------------------------------


def test_shows_remote_setup_needed_detects_a_missing_remote_setup():
    from btrfs_remote_backup.gui.remote_setup import shows_remote_setup_needed

    reported = (
        "config version 2: OK\n"
        "  source root -> / [enabled]\n"
        "  source home -> /home [enabled]\n"
        "destination ssh://btrfs-backup@backup.example.net:22022/mnt/backup-disk/"
        "btrfs-remote-backup: FAILED\n"
        "  destination configuration is invalid:\n"
        "- SSH Key Path does not exist: /var/lib/btrfs-remote-backup/ssh/id_ed25519\n"
        "- SSH known-hosts parent does not exist: /var/lib/btrfs-remote-backup/ssh\n"
        "daemon: NOT RUNNING\n"
        "  systemd: LoadState=loaded ActiveState=inactive SubState=dead\n"
    )
    assert shows_remote_setup_needed(reported) is True


def test_shows_remote_setup_needed_on_connection_failure_and_bad_config():
    from btrfs_remote_backup.gui.remote_setup import shows_remote_setup_needed

    connection_failed = (
        "config version 2: OK\n"
        "destination ssh://backup.example.net:22/mnt/backup: FAILED\n"
        "  ssh: Could not resolve hostname backup.example.net\n"
    )
    assert shows_remote_setup_needed(connection_failed) is True
    assert shows_remote_setup_needed(
        "[ERROR] configuration error: configuration file not found: /etc/x/config.toml"
    ) is True
    assert shows_remote_setup_needed(
        "[ERROR] operation failed: [Errno 13] Permission denied: "
        "'/etc/btrfs-remote-backup/config.toml'"
    ) is True


def test_shows_remote_setup_needed_ignores_a_healthy_setup():
    from btrfs_remote_backup.gui.remote_setup import shows_remote_setup_needed

    healthy = (
        "config version 2: OK\n"
        "  source root -> / [enabled]\n"
        "destination ssh://btrfs-backup@backup.example.net:22/mnt/backup: reachable\n"
        "daemon: running\n"
    )
    assert shows_remote_setup_needed(healthy) is False
    assert shows_remote_setup_needed("") is False
    assert shows_remote_setup_needed("Permission denied: /run/lock") is False


def test_save_setup_result_updates_readable_config(tmp_path, monkeypatch):
    from btrfs_remote_backup.gui import remote_setup

    config_path = tmp_path / "config.toml"
    config_path.write_text(
        "version = 2\n"
        "[[source]]\n"
        f'subvolume = "{tmp_path / "home"}"\n'
        'name = "home"\n'
        "enabled = true\n"
        "[destination]\n"
        'type = "local"\n'
        f'local_path = "{tmp_path / "old-dest"}"\n'
        "[retention.remote]\n"
        "keep_daily = 7\n"
        "[retention.local]\n"
        "keep_snapshots = 3\n"
    )
    written = {}
    monkeypatch.setattr(
        "btrfs_remote_backup.gui.auth_helper.write_file_privileged",
        lambda path_str, content: written.update({path_str: content}),
    )

    from btrfs_remote_backup.config import load_config

    remote_setup.save_setup_result(
        {"type": "ssh", "host": "backup.example", "port": 2222, "path": "/srv/backup"},
        {"keep_all_hours": 1, "keep_hourly": 2, "keep_daily": 3,
         "keep_weekly": 4, "keep_monthly": 5, "keep_yearly": 6},
        config_path=config_path,
        base=load_config(config_path),
    )

    content = written[str(config_path)]
    assert 'type = "ssh"' in content
    assert 'remote_path = "/srv/backup"' in content
    assert f'local_path = "{tmp_path / "old-dest"}"' in content, "local path is kept"
    assert 'host = "backup.example"' in content
    assert "port = 2222" in content
    assert 'name = "home"' in content, "existing sources must be kept"
    assert "keep_daily = 3" in content, "working retention must be applied"


def test_save_setup_result_writes_fresh_config_without_a_base(tmp_path, monkeypatch):
    from btrfs_remote_backup.gui import remote_setup

    config_path = tmp_path / "config.toml"
    written = {}
    monkeypatch.setattr(
        "btrfs_remote_backup.gui.auth_helper.write_file_privileged",
        lambda path_str, content: written.update({path_str: content}),
    )

    remote_setup.save_setup_result(
        {"type": "ssh", "host": "backup.example", "user": "btrfs-backup"},
        {},
        config_path=config_path,
    )

    content = written[str(config_path)]
    assert 'host = "backup.example"' in content
    assert "version = 2" in content
    assert "[[source]]" in content


# ---- runtime SSH key handling ---------------------------------------------


def test_generate_runtime_key_reuses_existing_key_pair(tmp_path, monkeypatch):
    from btrfs_remote_backup.gui import remote_setup

    key = tmp_path / "id_ed25519"
    key.write_text("private")
    key.chmod(0o600)
    pub = tmp_path / "id_ed25519.pub"
    pub.write_text("ssh-ed25519 AAAA\n")
    pub.chmod(0o644)
    monkeypatch.setattr(
        "btrfs_remote_backup.gui.remote_setup.subprocess.run",
        lambda *args, **kwargs: pytest.fail("existing keys must not be regenerated"),
    )
    assert remote_setup.generate_runtime_key(key) == key


def test_generate_runtime_key_surfaces_elevated_diagnostics(tmp_path, monkeypatch):
    from btrfs_remote_backup.errors import BtrfsRemoteBackupError
    from btrfs_remote_backup.gui import remote_setup

    key = tmp_path / "ssh" / "id_ed25519"
    key.parent.mkdir()
    monkeypatch.setattr(
        remote_setup,
        "generate_ssh_key",
        lambda _path: (_ for _ in ()).throw(
            BtrfsRemoteBackupError("failed to generate SSH key: denied")
        ),
    )
    monkeypatch.setattr(
        remote_setup.shutil, "which", lambda name: f"/usr/bin/{name}"
    )

    def fake_run(cmd, **kwargs):
        import subprocess as sp

        return sp.CompletedProcess(
            cmd,
            1,
            stdout="",
            stderr="Saving key /var/lib/btrfs-remote-backup/ssh/id_ed25519 failed",
        )

    monkeypatch.setattr(remote_setup.subprocess, "run", fake_run)
    with pytest.raises(BtrfsRemoteBackupError) as excinfo:
        remote_setup.generate_runtime_key(key)
    message = str(excinfo.value)
    assert "exit 1" in message
    assert "Saving key" in message


def test_generate_runtime_key_secures_existing_key_via_helper(tmp_path, monkeypatch):
    from pathlib import Path

    from btrfs_remote_backup.gui import remote_setup

    key = tmp_path / "id_ed25519"
    key.write_text("private")
    key.chmod(0o644)  # wrong mode, and chmod is denied in this test
    pub = tmp_path / "id_ed25519.pub"
    pub.write_text("ssh-ed25519 AAAA\n")
    pub.chmod(0o600)  # wrong mode as well

    def deny(self, mode):
        raise PermissionError("Operation not permitted")

    monkeypatch.setattr(Path, "chmod", deny)
    secured = []
    monkeypatch.setattr(
        "btrfs_remote_backup.gui.auth_helper.chmod_file_privileged",
        lambda path_str, mode: secured.append((path_str, mode)),
    )
    assert remote_setup.generate_runtime_key(key) == key
    assert (str(key), 0o600) in secured
    assert (str(pub), 0o644) in secured


class _SetupClient:
    """Fake daemon client recording pause/resume around the remote setup."""

    def __init__(self, status: dict[str, str] | None, *, deny_pause: bool = False) -> None:
        self.status = status
        self.deny_pause = deny_pause
        self.connected = status is not None
        self.calls: list[str] = []

    async def connect(self) -> None:
        if self.status is None:
            raise RuntimeError("The name io.github.euku.BtrfsRemoteBackup1 was not provided")
        self.connected = True

    async def get_status(self) -> dict[str, str]:
        return dict(self.status or {})

    async def pause(self, minutes: int) -> bool:
        if self.deny_pause:
            raise PermissionError("not authorized")
        self.calls.append(f"pause {minutes}")
        return True

    async def resume(self) -> bool:
        self.calls.append("resume")
        return True


@pytest.mark.parametrize(
    ("status", "expected", "calls"),
    [
        ({"state": "idle"}, (False, True), ["pause 120"]),
        ({"state": "running"}, (True, False), []),
        ({"state": "paused"}, (False, False), []),
        ({"state": "error", "paused_until": "2026-10-10T22:00:00"}, (False, False), []),
        (None, (False, False), []),  # daemon unreachable: nothing can be running
    ],
)
def test_hold_backups_for_setup(status, expected, calls):
    import asyncio

    from btrfs_remote_backup.gui.remote_setup import hold_backups_for_setup

    client = _SetupClient(status)
    assert asyncio.run(hold_backups_for_setup(client)) == expected
    assert client.calls == calls


def test_hold_backups_for_setup_opens_wizard_when_pause_is_refused():
    import asyncio

    from btrfs_remote_backup.gui.remote_setup import hold_backups_for_setup

    client = _SetupClient({"state": "idle"}, deny_pause=True)
    assert asyncio.run(hold_backups_for_setup(client)) == (False, False)


@pytest.mark.parametrize("succeeded", [True, False])
def test_guarded_remote_setup_pauses_restarts_and_resumes(monkeypatch, succeeded):
    """Paused while the wizard is open; restarted (while paused) on success;
    resumed afterwards in either case."""
    import asyncio

    from btrfs_remote_backup.gui import auth_helper
    from btrfs_remote_backup.gui.remote_setup import run_guarded_remote_setup

    client = _SetupClient({"state": "idle"})

    async def restart(c):
        c.calls.append("restart")
        return True

    monkeypatch.setattr(auth_helper, "restart_daemon_and_connect", restart)

    def wizard() -> bool:
        client.calls.append("wizard")
        return succeeded

    assert asyncio.run(run_guarded_remote_setup(client, None, wizard)) is succeeded
    expected = ["pause 120", "wizard"] + (["restart"] if succeeded else []) + ["resume"]
    assert client.calls == expected


def test_guarded_remote_setup_resumes_when_the_wizard_crashes():
    import asyncio

    from btrfs_remote_backup.gui.remote_setup import run_guarded_remote_setup

    client = _SetupClient({"state": "idle"})

    def wizard() -> bool:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(run_guarded_remote_setup(client, None, wizard))
    assert client.calls == ["pause 120", "resume"]


def test_guarded_remote_setup_refuses_while_a_backup_runs(monkeypatch):
    import asyncio

    QtWidgets = pytest.importorskip("PyQt6.QtWidgets")
    from btrfs_remote_backup.gui.remote_setup import (
        BACKUP_RUNNING_MESSAGE,
        run_guarded_remote_setup,
    )

    shown: list[str] = []
    monkeypatch.setattr(
        QtWidgets.QMessageBox, "warning", staticmethod(lambda _p, _t, text: shown.append(text))
    )
    client = _SetupClient({"state": "running"})

    def wizard() -> bool:
        raise AssertionError("the wizard must not open during a backup")

    assert asyncio.run(run_guarded_remote_setup(client, None, wizard)) is False
    assert shown == [BACKUP_RUNNING_MESSAGE]
    assert client.calls == []


# ---- reading the root-owned configuration ---------------------------------


class _ConfigClient:
    def __init__(self, text: str | None = None, error: Exception | None = None) -> None:
        self.text = text
        self.error = error
        self.connected = True

    async def connect(self) -> None:
        self.connected = True

    async def get_config_file(self) -> str:
        if self.error is not None:
            raise self.error
        return self.text or ""


VALID_TOML = (
    'version = 2\n[[source]]\nsubvolume = "/home"\nname = "home"\n'
    '[destination]\ntype = "local"\nlocal_path = "/mnt/b"\n'
)


def _unreadable(tmp_path, monkeypatch):
    """A config path that raises PermissionError like a root-owned 0640 file."""
    from btrfs_remote_backup.gui import config_source

    path = tmp_path / "config.toml"
    path.write_text("version = 2\n")
    monkeypatch.setattr(config_source, "DEFAULT_CONFIG_PATH", path)
    original = Path.read_text

    def deny(self, *args, **kwargs):
        if self == path:
            raise PermissionError(13, "Permission denied", str(path))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", deny)
    return path


def test_unreadable_config_is_read_through_the_daemon(tmp_path, monkeypatch):
    import asyncio

    from btrfs_remote_backup.gui.config_source import load_current_config

    path = _unreadable(tmp_path, monkeypatch)
    config = asyncio.run(load_current_config(_ConfigClient(VALID_TOML), path))
    assert config.destination.path == Path("/mnt/b")


def test_unreadable_config_without_daemon_is_an_error_not_defaults(tmp_path, monkeypatch):
    import asyncio

    from btrfs_remote_backup.gui.config_source import (
        ConfigUnavailable,
        load_config_for_update,
        load_current_config,
    )

    path = _unreadable(tmp_path, monkeypatch)
    client = _ConfigClient(error=RuntimeError("not connected to the backup service"))
    with pytest.raises(ConfigUnavailable, match="Permission denied"):
        asyncio.run(load_current_config(client, path))
    config, problem = asyncio.run(load_config_for_update(client, path))
    assert config is None
    assert "not connected" in problem


class _StoppedDaemonClient(_ConfigClient):
    """A client whose daemon is down until something starts it."""

    def __init__(self) -> None:
        super().__init__(VALID_TOML)
        self.connected = False
        self.running = False

    async def connect(self) -> None:
        if not self.running:
            raise RuntimeError(
                "The name io.github.euku.BtrfsRemoteBackup1 was not provided by any .service files"
            )
        self.connected = True


@pytest.mark.parametrize("starts", [True, False])
def test_setup_starts_a_stopped_daemon_to_read_the_config(tmp_path, monkeypatch, starts):
    """Regression: with the daemon stopped, the remote setup offered to
    replace the whole configuration instead of starting the daemon."""
    import asyncio

    from btrfs_remote_backup.gui import auth_helper
    from btrfs_remote_backup.gui.remote_setup import load_config_for_setup

    _unreadable(tmp_path, monkeypatch)
    client = _StoppedDaemonClient()

    async def restart(c):
        c.running = starts
        if starts:
            await c.connect()
        return starts

    monkeypatch.setattr(auth_helper, "restart_daemon_and_connect", restart)
    config, problem = asyncio.run(load_config_for_setup(client))
    if starts:
        assert problem == ""
        assert config.destination.path == Path("/mnt/b")
    else:
        assert config is None
        assert "was not provided" in problem


def test_setup_does_not_restart_a_running_daemon_for_a_bad_config(tmp_path, monkeypatch):
    import asyncio

    from btrfs_remote_backup.gui import auth_helper
    from btrfs_remote_backup.gui.remote_setup import load_config_for_setup

    _unreadable(tmp_path, monkeypatch)

    async def restart(_c):
        raise AssertionError("a reachable daemon must not be restarted")

    monkeypatch.setattr(auth_helper, "restart_daemon_and_connect", restart)
    config, problem = asyncio.run(load_config_for_setup(_ConfigClient("not toml [")))
    assert config is None
    assert "invalid TOML" in problem


def test_missing_config_is_reported_as_missing(tmp_path):
    import asyncio

    from btrfs_remote_backup.gui.config_source import load_config_for_update

    assert asyncio.run(load_config_for_update(None, tmp_path / "absent.toml")) == (None, "")


def test_settings_destination_paths_swap_with_the_type():
    from btrfs_remote_backup.config import parse_config
    from btrfs_remote_backup.gui.settings import DestinationPaths

    config = parse_config(
        {"version": 2, "source": [{"subvolume": "/home"}],
         "destination": {"type": "ssh", "host": "h", "remote_path": "/srv/b",
                         "local_path": "/mnt/usb"}}
    )
    paths = DestinationPaths.from_destination(config.destination)
    assert paths.switch("local", "/srv/edited") == "/mnt/usb"
    assert paths.as_dict("/mnt/usb2") == {"path": "/mnt/usb2", "other_path": "/srv/edited"}
    assert paths.switch("ssh", "/mnt/usb2") == "/srv/edited"
    assert DestinationPaths("local").switch("ssh", "/mnt/x") == ""
