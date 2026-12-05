"""Tests for the 5-minute privileged authorization cache.

Client side: a privileged helper must be spawned at most once per window
and reused for later writes, with proper expiry and failure handling.
Worker side: the root helper must enforce its deadline, protocol and
write-safety rules on its own.
"""

from __future__ import annotations

import base64
import os
import stat
import time

import pytest

from btrfs_remote_backup.gui import auth_helper
from btrfs_remote_backup.gui.auth_helper import (
    AUTH_CACHE_SECONDS,
    is_auth_valid,
    write_file_privileged,
)

# ---- fakes ---------------------------------------------------------------


class FakePipe:
    """Text-mode pipe stand-in recording everything written to it."""

    def __init__(
        self,
        responses: list[str] | None = None,
        read: str = "",
        default: str = "",
    ) -> None:
        self.lines: list[str] = []
        self._responses = list(responses or [])
        self._read = read
        self._default = default
        self.closed = False

    def write(self, text: str) -> int:
        self.lines.append(text)
        return len(text)

    def flush(self) -> None:
        return None

    def readline(self) -> str:
        if self._responses:
            return self._responses.pop(0)
        return self._default

    def read(self) -> str:
        return self._read

    def close(self) -> None:
        self.closed = True


class FakeHelper:
    """Minimal subprocess.Popen stand-in for the privileged helper."""

    def __init__(self, responses: list[str] | None = None, stderr: str = "") -> None:
        self.stdin: FakePipe | None = FakePipe()
        self.stdout: FakePipe | None = FakePipe(responses, default="ok\n")
        self.stderr: FakePipe | None = FakePipe(read=stderr)
        self._returncode: int | None = None

    def poll(self) -> int | None:
        return self._returncode

    def wait(self, timeout: float | None = None) -> int:
        if self._returncode is None:
            self._returncode = 0
        return self._returncode

    def terminate(self) -> None:
        self._returncode = -15

    def kill(self) -> None:
        self._returncode = -9


@pytest.fixture(autouse=True)
def clean_state():
    """Never leak cached authorization between tests."""
    auth_helper._stop_helper()
    yield
    auth_helper._stop_helper()


@pytest.fixture
def no_direct_write(monkeypatch):
    """Force the elevated code path regardless of test file permissions."""
    monkeypatch.setattr(auth_helper, "_direct_write", lambda path, content: False)


def spawn_recorder(monkeypatch, responses_per_spawn: list[list[str] | str]):
    """Replace _spawn_helper with fakes; returns the list of spawned fakes."""
    spawned: list[FakeHelper] = []
    queue = list(responses_per_spawn)

    def _spawn() -> FakeHelper:
        spec = queue.pop(0) if queue else ["ok\n"]
        helper = FakeHelper(spec if isinstance(spec, list) else [spec])
        spawned.append(helper)
        return helper

    monkeypatch.setattr(auth_helper, "_spawn_helper", _spawn)
    return spawned


# ---- authorization cache window ------------------------------------------


def test_is_auth_valid_false_without_authorization():
    assert is_auth_valid() is False


def test_is_auth_valid_inside_window(monkeypatch):
    helper = FakeHelper()
    monkeypatch.setattr(auth_helper, "_HELPER", helper)
    monkeypatch.setattr(auth_helper, "_LAST_AUTH_TIME", 1_000.0)
    assert is_auth_valid(now=1_000.0 + AUTH_CACHE_SECONDS - 1) is True


def test_is_auth_valid_false_after_five_minutes(monkeypatch):
    helper = FakeHelper()
    monkeypatch.setattr(auth_helper, "_HELPER", helper)
    monkeypatch.setattr(auth_helper, "_LAST_AUTH_TIME", 1_000.0)
    assert is_auth_valid(now=1_000.0 + AUTH_CACHE_SECONDS) is False


def test_is_auth_valid_false_when_helper_died(monkeypatch):
    helper = FakeHelper()
    helper.terminate()
    monkeypatch.setattr(auth_helper, "_HELPER", helper)
    monkeypatch.setattr(auth_helper, "_LAST_AUTH_TIME", time.time())
    assert is_auth_valid() is False


# ---- direct (non-elevated) writes ----------------------------------------


def test_direct_write_never_prompts(monkeypatch, tmp_path):
    monkeypatch.setattr(
        auth_helper,
        "_spawn_helper",
        lambda: pytest.fail("direct write must not spawn a privileged helper"),
    )
    target = tmp_path / "config.toml"
    write_file_privileged(str(target), "version = 1\n")
    assert target.read_text() == "version = 1\n"
    # No elevation happened, so no authorization must be cached.
    assert is_auth_valid() is False


# ---- cached privileged writes --------------------------------------------


def test_second_write_reuses_helper_without_new_prompt(
    monkeypatch, no_direct_write, tmp_path
):
    spawned = spawn_recorder(monkeypatch, [["ok\n"], ["ok\n"]])
    target = str(tmp_path / "config.toml")

    write_file_privileged(target, "first")
    first_auth_time = auth_helper._LAST_AUTH_TIME
    assert is_auth_valid() is True
    assert len(spawned) == 1

    write_file_privileged(target, "second")
    assert len(spawned) == 1, "second write must reuse the cached helper"
    assert auth_helper._LAST_AUTH_TIME == first_auth_time, "window must not slide"

    # Both requests must be well-formed protocol lines.
    requests = spawned[0].stdin.lines
    assert len(requests) == 2
    for request, expected in zip(requests, ["first", "second"], strict=True):
        verb, path_b64, body_b64 = request.rstrip("\n").split(" ")
        assert verb == "write"
        assert base64.b64decode(path_b64).decode() == target
        assert base64.b64decode(body_b64).decode() == expected


def test_expired_window_spawns_fresh_helper(
    monkeypatch, no_direct_write, tmp_path
):
    spawned = spawn_recorder(monkeypatch, [["ok\n"], ["ok\n"]])
    target = str(tmp_path / "config.toml")

    write_file_privileged(target, "first")
    # Simulate the end of the 5-minute window.
    monkeypatch.setattr(
        auth_helper, "_LAST_AUTH_TIME", time.time() - AUTH_CACHE_SECONDS - 1
    )
    write_file_privileged(target, "second")
    assert len(spawned) == 2, "expired authorization must prompt again"
    assert spawned[0].stdin.closed, "stale helper must be shut down"


def test_dead_helper_respawns_without_crashing(
    monkeypatch, no_direct_write, tmp_path
):
    spawned = spawn_recorder(monkeypatch, [["ok\n"], ["ok\n"], ["ok\n"]])
    target = str(tmp_path / "config.toml")

    write_file_privileged(target, "first")
    spawned[0].stdout._responses = [""]  # helper died without answering
    write_file_privileged(target, "second")
    assert len(spawned) == 2
    assert is_auth_valid() is True


def test_denied_authorization_raises_and_caches_nothing(
    monkeypatch, no_direct_write, tmp_path
):
    # EOF from the helper: pkexec/polkit refused or the user canceled,
    # with a diagnostic on stderr.
    monkeypatch.setattr(
        auth_helper,
        "_spawn_helper",
        lambda: FakeHelper([""], stderr="Not authorized\n"),
    )
    with pytest.raises(PermissionError, match="Not authorized"):
        write_file_privileged(str(tmp_path / "config.toml"), "x")
    assert auth_helper._HELPER is None
    assert is_auth_valid() is False


def test_helper_error_response_keeps_cached_authorization(
    monkeypatch, no_direct_write, tmp_path
):
    spawn_recorder(
        monkeypatch, [["ok\n", "err write failed: disk full\n"]]
    )
    target = str(tmp_path / "config.toml")

    write_file_privileged(target, "first")
    with pytest.raises(PermissionError, match="disk full"):
        write_file_privileged(target, "second")
    # The prompt succeeded; a refused request must not cost the user a
    # re-authentication within the window.
    assert is_auth_valid() is True
    assert len(auth_helper._HELPER.stdin.lines) == 2


def test_restart_daemon_service_privileged_succeeds(
    monkeypatch, no_direct_write
):
    import base64
    out_b64 = base64.b64encode(b"started service").decode("ascii")
    spawn_recorder(monkeypatch, [[f"ok {out_b64}\n"]])
    output = auth_helper.restart_daemon_service_privileged()
    assert output == "started service"
    assert is_auth_valid() is True


def test_oversized_content_fails_before_prompt(monkeypatch, no_direct_write):
    monkeypatch.setattr(auth_helper, "MAX_CONTENT_BYTES", 8)
    monkeypatch.setattr(
        auth_helper,
        "_spawn_helper",
        lambda: pytest.fail("oversized content must be rejected before pkexec"),
    )
    with pytest.raises(ValueError, match="content too large"):
        write_file_privileged("/etc/example.toml", "123456789")


# ---- worker command construction -----------------------------------------


def test_worker_command_is_pkexec_with_absolute_paths(monkeypatch):
    monkeypatch.setattr(
        auth_helper.shutil, "which", lambda name: f"/usr/bin/{name}"
    )
    cmd = auth_helper._worker_command()
    assert cmd[0] == "/usr/bin/pkexec"
    assert cmd[1] == "/usr/bin/env"
    assert any(arg.startswith("PYTHONPATH=") for arg in cmd)
    assert "-P" in cmd  # never import from the working directory
    assert "-m" in cmd
    assert "btrfs_remote_backup.gui.auth_helper" in cmd
    assert cmd[-1] == "--worker"
    assert all(os.path.isabs(arg.split("=")[0]) for arg in cmd[:2])


def test_worker_command_requires_pkexec(monkeypatch):
    monkeypatch.setattr(
        auth_helper.shutil,
        "which",
        lambda name: None if name == "pkexec" else f"/usr/bin/{name}",
    )
    with pytest.raises(PermissionError, match="pkexec not found"):
        auth_helper._worker_command()


# ---- worker protocol / security ------------------------------------------


def run_worker(
    requests: list[bytes],
    *,
    deadline_offset: float = 5.0,
    close_stdin: bool = True,
):
    """Feed raw request bytes to _serve and return (exit_code, responses)."""
    read_fd, write_fd = os.pipe()
    out_read, out_write = os.pipe()
    for chunk in requests:
        os.write(write_fd, chunk)
    if close_stdin:
        os.close(write_fd)
        write_fd = -1
    try:
        code = auth_helper._serve(read_fd, out_write, time.time() + deadline_offset)
    finally:
        if write_fd >= 0:
            os.close(write_fd)
        os.close(out_write)
        os.close(read_fd)
    responses = b""
    while True:
        chunk = os.read(out_read, 65536)
        if not chunk:
            break
        responses += chunk
    os.close(out_read)
    return code, responses.decode()


def test_worker_writes_file_and_answers_ok(tmp_path):
    target = tmp_path / "conf" / "config.toml"
    request = auth_helper._encode_request(str(target), "hello = true\n")
    code, responses = run_worker([request.encode()])
    assert code == 0
    assert responses == "ok\n"
    assert target.read_text() == "hello = true\n"


def test_worker_exits_on_client_disconnect():
    code, responses = run_worker([])
    assert code == 0
    assert responses == ""


def test_worker_exits_when_deadline_passed():
    code, responses = run_worker([], deadline_offset=-1)
    assert code == 0
    assert responses == ""


def test_worker_waits_out_deadline_without_requests():
    start = time.time()
    code, responses = run_worker([], deadline_offset=0.1)
    assert code == 0
    assert responses == ""
    assert time.time() - start < 5


def test_worker_rejects_protocol_violation_and_exits():
    code, responses = run_worker([b"rm -rf /\n"])
    assert code == 1
    assert responses.startswith("err protocol")


def test_worker_handles_systemctl_request(monkeypatch):
    monkeypatch.setattr(
        auth_helper.subprocess,
        "run",
        lambda cmd, capture_output, text, timeout, check: auth_helper.subprocess.CompletedProcess(
            cmd, 0, stdout=f"ran {' '.join(cmd)}\n", stderr=""
        ),
    )
    code, responses = run_worker([b"systemctl\n"])
    assert code == 0
    assert responses.startswith("ok ")
    decoded = base64.b64decode(responses[3:].strip()).decode("utf-8")
    assert "$ systemctl daemon-reload" in decoded
    assert "$ systemctl enable btrfs-remote-backup-daemon" in decoded
    assert "$ systemctl restart btrfs-remote-backup-daemon" in decoded
    assert "$ systemctl status btrfs-remote-backup-daemon" in decoded


def test_worker_rejects_non_ascii_and_exits():
    code, responses = run_worker([b"\xff\xfe\n"])
    assert code == 1
    assert responses.startswith("err protocol")


def test_worker_rejects_relative_path_but_keeps_serving(tmp_path):
    request = auth_helper._encode_request("relative/path.toml", "data")
    code, responses = run_worker([request.encode()])
    assert code == 0
    assert responses == "err invalid path\n"
    assert not (tmp_path / "relative").exists()


def test_worker_rejects_nul_in_path():
    path_token = base64.b64encode(b"/tmp/evil\x00name").decode()
    body = base64.b64encode(b"x").decode()
    code, responses = run_worker([f"write {path_token} {body}\n".encode()])
    assert code == 0
    assert responses == "err invalid path\n"


def test_worker_enforces_content_size_cap(monkeypatch, tmp_path):
    monkeypatch.setattr(auth_helper, "MAX_CONTENT_BYTES", 4)
    path_token = base64.b64encode(str(tmp_path / "big").encode()).decode()
    body = base64.b64encode(b"too big for the cap").decode()
    code, responses = run_worker([f"write {path_token} {body}\n".encode()])
    assert code == 0
    assert responses == "err content too large\n"
    assert not (tmp_path / "big").exists()


def test_worker_write_failure_is_reported_not_fatal(tmp_path):
    # A path whose parent component is a regular file cannot be created.
    blocker = tmp_path / "blocker"
    blocker.write_text("i am a file")
    request = auth_helper._encode_request(str(blocker / "child"), "data")
    code, responses = run_worker([request.encode()])
    assert code == 0
    assert responses.startswith("err write failed")


# ---- atomic write safety --------------------------------------------------


def test_atomic_write_preserves_file_mode(tmp_path):
    target = tmp_path / "config.toml"
    target.write_text("old")
    os.chmod(target, 0o640)
    auth_helper._atomic_write(str(target), b"new")
    assert target.read_text() == "new"
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o640


def test_atomic_write_replaces_symlink_instead_of_following(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("untouched")
    link = tmp_path / "config.toml"
    link.symlink_to(secret)

    auth_helper._atomic_write(str(link), b"payload")

    assert secret.read_text() == "untouched"  # symlink target untouched
    assert link.is_symlink() is False
    assert link.read_text() == "payload"


def test_atomic_write_leaves_no_temp_files_on_success(tmp_path):
    target = tmp_path / "config.toml"
    auth_helper._atomic_write(str(target), b"data")
    assert [p.name for p in tmp_path.iterdir()] == ["config.toml"]


# ---- worker entry point ---------------------------------------------------


def test_worker_main_rejects_bad_argv():
    assert auth_helper._worker_main([]) == 2
    assert auth_helper._worker_main(["--worker", "extra"]) == 2


@pytest.mark.skipif(os.geteuid() == 0, reason="runs only for non-root users")
def test_worker_main_refuses_non_root():
    assert auth_helper._worker_main(["--worker"]) == 1


# ---- privileged diagnostic commands --------------------------------------


def test_run_command_privileged_decodes_exit_code_and_output(monkeypatch):
    payload = base64.b64encode(b"3\nconfig version 2: OK").decode("ascii")
    spawn_recorder(monkeypatch, [[f"ok {payload}\n"]])
    returncode, output = auth_helper.run_command_privileged("check")
    assert returncode == 3
    assert output == "config version 2: OK"
    assert is_auth_valid() is True
    assert auth_helper._HELPER.stdin.lines == ["run check\n"]


def test_run_command_privileged_reuses_cached_helper(monkeypatch):
    payload = base64.b64encode(b"0\nfine\n").decode("ascii")
    spawned = spawn_recorder(monkeypatch, [[f"ok {payload}\n"], [f"ok {payload}\n"]])
    auth_helper.run_command_privileged("check")
    auth_helper.run_command_privileged("check")
    assert len(spawned) == 1, "second call must reuse the cached helper"
    assert auth_helper._HELPER.stdin.lines == ["run check\n", "run check\n"]


def test_run_command_privileged_rejects_unknown_subcommand(monkeypatch):
    monkeypatch.setattr(
        auth_helper,
        "_spawn_helper",
        lambda: pytest.fail("an unknown command must be rejected before pkexec"),
    )
    with pytest.raises(ValueError, match="not allowed"):
        auth_helper.run_command_privileged("backup --full")


def test_worker_run_request_executes_allowlisted_command(monkeypatch):
    import subprocess as sp

    monkeypatch.setattr(
        auth_helper.subprocess,
        "run",
        lambda cmd, **kwargs: sp.CompletedProcess(cmd, 0, stdout="config version 2: OK", stderr=""),
    )
    code, responses = run_worker([b"run check\n"])
    assert code == 0
    assert responses.startswith("ok ")
    decoded = base64.b64decode(responses[3:].strip()).decode("utf-8")
    assert decoded == "0\nconfig version 2: OK"


def test_worker_run_request_rejects_unknown_subcommand():
    code, responses = run_worker([b"run backup\n"])
    assert code == 0, "a refused command is a reply, not a protocol violation"
    assert responses.startswith("err command not allowed")


# ---- privileged chmod -----------------------------------------------------


def test_chmod_file_privileged_applies_mode_directly(monkeypatch, tmp_path):
    import stat

    monkeypatch.setattr(
        auth_helper,
        "_spawn_helper",
        lambda: pytest.fail("a chmod-able file must not spawn a privileged helper"),
    )
    target = tmp_path / "id_ed25519"
    target.write_text("key")
    target.chmod(0o644)
    auth_helper.chmod_file_privileged(str(target), 0o600)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert is_auth_valid() is False


def test_chmod_file_privileged_uses_helper_when_denied(monkeypatch):
    spawned = spawn_recorder(monkeypatch, [["ok\n"]])

    def deny(_path, _mode):
        raise PermissionError("denied")

    monkeypatch.setattr(auth_helper.os, "chmod", deny)
    auth_helper.chmod_file_privileged(
        "/var/lib/btrfs-remote-backup/ssh/id_ed25519", 0o600
    )
    assert is_auth_valid() is True
    verb, token, mode = spawned[0].stdin.lines[0].rstrip("\n").split(" ")
    assert verb == "chmod"
    assert base64.b64decode(token).decode() == "/var/lib/btrfs-remote-backup/ssh/id_ed25519"
    assert mode == "600"


def test_chmod_file_privileged_rejects_invalid_mode():
    with pytest.raises(ValueError, match="invalid mode"):
        auth_helper.chmod_file_privileged("/etc/passwd", 0o1000)


def test_worker_chmod_request_sets_mode(tmp_path):
    import stat

    target = tmp_path / "id_ed25519"
    target.write_text("key")
    target.chmod(0o644)
    token = base64.b64encode(str(target).encode()).decode("ascii")
    code, responses = run_worker([f"chmod {token} 600\n".encode()])
    assert code == 0
    assert responses == "ok\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_worker_chmod_rejects_relative_path_but_keeps_serving(tmp_path):
    import stat

    token = base64.b64encode(b"relative/id_ed25519").decode("ascii")
    target = tmp_path / "k"
    target.write_text("x")
    target.chmod(0o644)
    good = base64.b64encode(str(target).encode()).decode("ascii")
    code, responses = run_worker(
        [f"chmod {token} 600\n".encode(), f"chmod {good} 600\n".encode()]
    )
    assert code == 0
    assert responses == "err invalid path\nok\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_worker_chmod_rejects_bad_mode(tmp_path):
    target = tmp_path / "k"
    target.write_text("x")
    token = base64.b64encode(str(target).encode()).decode("ascii")
    code, responses = run_worker([f"chmod {token} 10000\n".encode()])
    assert code == 0
    assert responses == "err invalid mode\n"


def test_verify_request_reports_failure_cause(monkeypatch):
    import base64
    import json
    import os

    from btrfs_remote_backup.gui import auth_helper

    def failing(destination):
        raise RuntimeError("Permission denied (publickey).")

    monkeypatch.setattr(
        "btrfs_remote_backup.core.setup.test_destination_connection", failing
    )
    token = base64.b64encode(
        json.dumps({"host": "h", "user": "u", "path": "/x", "key": "/k"}).encode()
    ).decode()
    read_fd, write_fd = os.pipe()
    assert auth_helper._handle_verify_request(token, write_fd) is True
    status, _, payload = os.read(read_fd, 4096).decode().strip().partition(" ")
    assert status == "ok"
    code, _, output = base64.b64decode(payload).decode().partition("\n")
    assert code == "1"
    assert "Permission denied (publickey)" in output


class _FlakyClient:
    """Connects only after the service has had a moment to come up."""

    def __init__(self, fail_first: int) -> None:
        self.fail_first = fail_first
        self.attempts = 0
        self.connected = False

    async def connect(self) -> None:
        self.attempts += 1
        if self.attempts <= self.fail_first:
            raise RuntimeError("The name io.github.euku.BtrfsRemoteBackup1 was not provided")
        self.connected = True


def test_restart_daemon_and_connect_retries_until_connected(monkeypatch):
    import asyncio

    started: list[bool] = []
    monkeypatch.setattr(
        auth_helper, "restart_daemon_service_privileged", lambda: started.append(True) or ""
    )
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    client = _FlakyClient(fail_first=2)
    assert asyncio.run(auth_helper.restart_daemon_and_connect(client)) is True
    assert started == [True]
    assert client.attempts == 3


def test_restart_daemon_and_connect_gives_up_when_start_is_refused(monkeypatch):
    import asyncio

    def refuse() -> str:
        raise PermissionError("authorization failed")

    monkeypatch.setattr(auth_helper, "restart_daemon_service_privileged", refuse)
    client = _FlakyClient(fail_first=0)
    assert asyncio.run(auth_helper.restart_daemon_and_connect(client)) is False
    assert client.attempts == 0


async def _no_sleep(_seconds: float) -> None:
    return None


def test_restart_outcome_follows_the_reported_service_state(monkeypatch, no_direct_write, caplog):
    import base64
    import logging

    from btrfs_remote_backup.journal import AUDIT_LOGGER

    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)
    for status in (b"Active: active (running)", b"Active: failed (Result: exit-code)"):
        auth_helper._stop_helper()
        spawn_recorder(monkeypatch, [[f"ok {base64.b64encode(status).decode('ascii')}\n"]])
        auth_helper.restart_daemon_service_privileged()
    messages = [r.getMessage() for r in caplog.records if r.name == AUDIT_LOGGER]
    assert messages[0].startswith("user action restart-daemon: ok")
    assert messages[1].startswith("user action restart-daemon: not running")
