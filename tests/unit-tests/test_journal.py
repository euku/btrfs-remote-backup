"""Journal logging and the audit trail of user actions.

A real AF_UNIX datagram socket in ``tmp_path`` stands in for journald, so the
native protocol is checked end to end without touching the real journal.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import struct
import sys
from pathlib import Path

import pytest

from btrfs_remote_backup import journal
from btrfs_remote_backup.journal import (
    AUDIT_LOGGER,
    AUDIT_MESSAGE_ID,
    JournalHandler,
    audit,
    audited,
    encode_fields,
    setup_logging,
    stderr_is_journal,
)


def parse_datagram(data: bytes) -> dict[str, str]:
    """Decode journald's native format (both plain and binary-framed fields)."""
    fields: dict[str, str] = {}
    while data:
        line_end = data.index(b"\n")
        line = data[:line_end]
        if b"=" in line:
            key, _, value = line.partition(b"=")
            fields[key.decode()] = value.decode()
            data = data[line_end + 1 :]
        else:
            (size,) = struct.unpack("<Q", data[line_end + 1 : line_end + 9])
            start = line_end + 9
            fields[line.decode()] = data[start : start + size].decode()
            data = data[start + size + 1 :]
    return fields


@pytest.fixture
def fake_journald(tmp_path, monkeypatch):
    """A bound datagram socket that receives what the handler sends."""
    path = tmp_path / "journal.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    server.bind(str(path))
    server.settimeout(1)
    monkeypatch.setattr(journal, "JOURNAL_SOCKET", str(path))
    monkeypatch.delenv(journal.DISABLE_ENV, raising=False)
    monkeypatch.delenv("JOURNAL_STREAM", raising=False)

    def receive_all() -> list[dict[str, str]]:
        server.setblocking(False)
        records = []
        try:
            while True:
                records.append(parse_datagram(server.recv(1 << 20)))
        except BlockingIOError:
            pass
        return records

    yield receive_all
    server.close()


@pytest.fixture(autouse=True)
def restore_root_logger():
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    for handler in list(root.handlers):
        if handler not in handlers:
            root.removeHandler(handler)
            handler.close()
    for handler in handlers:
        if handler not in root.handlers:
            root.addHandler(handler)
    root.setLevel(level)


def test_encode_fields_uses_binary_framing_for_multiline_values():
    data = encode_fields({"MESSAGE": "line one\nline two", "PRIORITY": 6, "SKIP": None})
    assert data == (
        b"MESSAGE\n" + struct.pack("<Q", 17) + b"line one\nline two\n" + b"PRIORITY=6\n"
    )
    assert parse_datagram(data) == {"MESSAGE": "line one\nline two", "PRIORITY": "6"}


def test_handler_sends_identifier_priority_and_extra_fields(fake_journald):
    logger = logging.getLogger("test.journal.handler")
    handler = JournalHandler("btrfs-remote-backup-test")
    logger.addHandler(handler)
    try:
        logger.warning("disk %s", "full", extra={"journal_fields": {"brb_source": "home"}})
    finally:
        logger.removeHandler(handler)
        handler.close()
    (record,) = fake_journald()
    assert record["MESSAGE"] == "disk full"
    assert record["PRIORITY"] == "4"
    assert record["SYSLOG_IDENTIFIER"] == "btrfs-remote-backup-test"
    assert record["LOGGER"] == "test.journal.handler"
    assert record["BRB_SOURCE"] == "home"


def test_handler_never_raises_without_a_journal(tmp_path):
    handler = JournalHandler("x", socket_path=str(tmp_path / "missing.sock"))
    record = logging.LogRecord("x", logging.ERROR, __file__, 1, "boom", None, None)
    handler.emit(record)  # must not raise
    handler.close()


def test_stderr_is_journal_matches_device_and_inode(tmp_path, monkeypatch):
    with open(tmp_path / "stream", "w") as stream:
        st = os.fstat(stream.fileno())
        monkeypatch.setenv("JOURNAL_STREAM", f"{st.st_dev}:{st.st_ino}")
        assert stderr_is_journal(stream)
        monkeypatch.setenv("JOURNAL_STREAM", f"{st.st_dev}:{st.st_ino + 1}")
        assert not stderr_is_journal(stream)
        monkeypatch.setenv("JOURNAL_STREAM", "garbage")
        assert not stderr_is_journal(stream)
        monkeypatch.delenv("JOURNAL_STREAM")
        assert not stderr_is_journal(stream)


def test_setup_logging_without_journal_keeps_only_the_console():
    # The autouse conftest fixture disables the journal for every test.
    setup_logging("btrfs-remote-backup-test", console_level=logging.WARNING)
    handlers = logging.getLogger().handlers
    assert len(handlers) == 1
    assert not isinstance(handlers[0], JournalHandler)


def test_quiet_console_still_journals_audit_records(fake_journald):
    setup_logging(
        "btrfs-remote-backup-test",
        console_level=logging.WARNING,
        journal_level=logging.INFO,
    )
    kinds = {type(handler) for handler in logging.getLogger().handlers}
    assert kinds == {logging.StreamHandler, JournalHandler}
    audit("save-config", path="/etc/btrfs-remote-backup/config.toml")
    (record,) = fake_journald()
    assert record["MESSAGE_ID"] == AUDIT_MESSAGE_ID
    assert record["BRB_ACTION"] == "save-config"
    assert record["BRB_OUTCOME"] == "ok"
    assert record["SYSLOG_IDENTIFIER"] == "btrfs-remote-backup-test"
    assert "user action save-config: ok" in record["MESSAGE"]


def test_service_stderr_is_replaced_by_native_journal(fake_journald, monkeypatch):
    st = os.fstat(sys.stderr.fileno())
    monkeypatch.setenv("JOURNAL_STREAM", f"{st.st_dev}:{st.st_ino}")
    setup_logging("btrfs-remote-backup-daemon")
    handlers = logging.getLogger().handlers
    assert len(handlers) == 1 and isinstance(handlers[0], JournalHandler)


def test_audited_records_outcome_and_actor(caplog, monkeypatch):
    monkeypatch.setenv("SUDO_USER", "alice")
    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)
    with audited("restore-files", source="home", paths=["a", "b c"]) as record:
        record.details["restored_to"] = Path("/home/alice/restored")
    with pytest.raises(RuntimeError), audited("prune-snapshot", snapshot="s1"):
        raise RuntimeError("btrfs delete failed\nmore detail")
    with audited("start-backup") as record:
        record.outcome = "refused"

    messages = [(r.levelno, r.getMessage()) for r in caplog.records if r.name == AUDIT_LOGGER]
    assert len(messages) == 3
    level, text = messages[0]
    assert level == logging.INFO
    assert text.startswith("user action restore-files: ok source=home paths=a,'b c'")
    assert "restored_to=/home/alice/restored" in text
    assert "by alice (via sudo as" in text
    assert messages[1][0] == logging.WARNING
    assert "prune-snapshot: failed (btrfs delete failed) snapshot=s1" in messages[1][1]
    assert messages[2][0] == logging.WARNING
    assert "start-backup: refused" in messages[2][1]


class FakeInterface:
    def __init__(self, result: bool) -> None:
        self.result = result
        self.calls: list[tuple] = []

    async def call_start_backup(self, sources, full):
        self.calls.append(("start", sources, full))
        return self.result

    async def call_set_schedule(self, mode, custom):
        self.calls.append(("schedule", mode, custom))
        return self.result

    async def call_get_status(self):
        return {"state": "idle"}

    async def call_pause_transfer(self):
        self.calls.append(("pause-transfer",))
        return self.result

    async def call_resume_transfer(self):
        self.calls.append(("resume-transfer",))
        return True

    async def call_get_config_file(self):
        return "version = 2\n"


def test_client_records_daemon_requests_but_not_queries(caplog):
    from btrfs_remote_backup.gui.client import DBusBackupClient

    client = DBusBackupClient()
    client._iface = FakeInterface(result=False)
    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)

    async def scenario() -> None:
        assert await client.start_backup(["home"], full=True) is False
        await client.set_schedule("daily", "")
        await client.get_status()

    asyncio.run(scenario())
    messages = [r.getMessage() for r in caplog.records if r.name == AUDIT_LOGGER]
    assert len(messages) == 2
    assert messages[0].startswith("user action start-backup: refused sources=home full=True")
    assert messages[1].startswith("user action set-schedule: refused mode=daily")


def test_client_records_transfer_pause_and_resume(caplog):
    from btrfs_remote_backup.gui.client import DBusBackupClient

    client = DBusBackupClient()
    client._iface = FakeInterface(result=False)
    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)

    async def scenario() -> None:
        assert await client.pause_transfer() is False
        assert await client.resume_transfer() is True
        await client.get_config_file()

    asyncio.run(scenario())
    messages = [r.getMessage() for r in caplog.records if r.name == AUDIT_LOGGER]
    assert len(messages) == 2
    assert messages[0].startswith("user action pause-transfer: refused")
    assert messages[1].startswith("user action resume-transfer: ok")


def test_unprivileged_settings_write_is_still_audited(tmp_path, caplog):
    from btrfs_remote_backup.gui import auth_helper

    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)
    target = tmp_path / "config.toml"
    auth_helper.write_file_privileged(str(target), "version = 2\n")
    assert target.read_text() == "version = 2\n"
    (message,) = [r.getMessage() for r in caplog.records if r.name == AUDIT_LOGGER]
    assert message.startswith(f"user action write-file: ok path={target} bytes=12")


def test_changed_settings_names_only_what_differs():
    from btrfs_remote_backup.config import parse_config
    from btrfs_remote_backup.core.setup import changed_settings

    base = {
        "version": 2,
        "sources": [{"subvolume": "/home", "name": "home"}],
        "destination": {"type": "local", "local_path": "/mnt/backup"},
        "retention": {"remote": {"keep_daily": 14}},
    }
    before = parse_config(base)
    after = parse_config({**base, "retention": {"remote": {"keep_daily": 30}}})
    assert changed_settings(before, after) == ["retention.keep_daily"]
    assert changed_settings(before, before) == []
    assert changed_settings(None, after) == ["(all)"]


def test_cli_restore_is_audited_even_when_quiet(tmp_path, monkeypatch, fake_journald):
    from btrfs_remote_backup import restore as restore_package
    from btrfs_remote_backup.cli.main import main
    from btrfs_remote_backup.restore.service import RestoreResult

    class FakeRestoreService:
        def __init__(self, config) -> None:
            pass

        def restore_paths(self, source, name, paths, target, overwrite=False):
            return RestoreResult(destination=tmp_path / "out", restored=tuple(paths))

    monkeypatch.setattr(restore_package, "RestoreService", FakeRestoreService)
    config = tmp_path / "config.toml"
    config.write_text(
        'version = 2\n[[source]]\nsubvolume = "/home"\nname = "home"\n'
        f'[destination]\ntype = "local"\nlocal_path = "{tmp_path}"\n'
    )
    code = main(["-q", "-c", str(config), "restore", "home", "2026-01-01_00-00-00", "doc"])
    assert code == 0
    audits = [r for r in fake_journald() if r.get("MESSAGE_ID") == AUDIT_MESSAGE_ID]
    (record,) = audits
    assert record["SYSLOG_IDENTIFIER"] == "btrfs-remote-backup"
    assert record["MESSAGE"].startswith(
        "user action restore-files: ok source=home snapshot=2026-01-01_00-00-00 paths=doc"
    )


def test_cli_read_only_and_dry_run_commands_are_not_audited(tmp_path, caplog):
    from btrfs_remote_backup.cli.main import main

    (tmp_path / "live" / "home").mkdir(parents=True)
    (tmp_path / "snaps").mkdir()
    (tmp_path / "dest").mkdir()
    config = tmp_path / "config.toml"
    config.write_text(
        f'version = 2\n[paths]\nsnapshot_base = "{tmp_path}/snaps"\n'
        f'state = "{tmp_path}/state.db"\nlock = "{tmp_path}/run.lock"\n'
        f'[[source]]\nsubvolume = "{tmp_path}/live/home"\nname = "home"\n'
        f'[destination]\ntype = "local"\nlocal_path = "{tmp_path}/dest"\n'
    )
    records: list[logging.LogRecord] = []

    class Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    collector = Collect()
    logging.getLogger(AUDIT_LOGGER).addHandler(collector)
    try:
        assert main(["-c", str(config), "config"]) == 0
        assert main(["-c", str(config), "prune", "--dry-run"]) == 0
    finally:
        logging.getLogger(AUDIT_LOGGER).removeHandler(collector)
    assert records == []


def test_service_falls_back_to_stderr_when_the_socket_refuses(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv(journal.DISABLE_ENV, raising=False)
    sock = tmp_path / "journal.sock"
    sock.touch()  # exists, but nothing listens: sendto fails
    monkeypatch.setattr(journal, "JOURNAL_SOCKET", str(sock))
    monkeypatch.setattr(journal, "stderr_is_journal", lambda stream=None: True)
    setup_logging("btrfs-remote-backup-daemon")
    logging.getLogger("daemon.test").error("lost the bus")
    assert "ERROR daemon.test: lost the bus" in capsys.readouterr().err


def test_plain_handler_has_no_stderr_fallback(tmp_path, capsys):
    # The auth helper's stderr is a pipe that must never fill up.
    handler = JournalHandler("x", socket_path=str(tmp_path / "missing.sock"))
    handler.emit(logging.LogRecord("x", logging.ERROR, __file__, 1, "boom", None, None))
    assert capsys.readouterr().err == ""
