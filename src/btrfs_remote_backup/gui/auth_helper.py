"""Privileged file writes with a 5-minute authorization cache.

A privileged change is authorized once with ``pkexec``.  Instead of exiting
after a single write, the authorized process stays alive as a narrowly
scoped helper that can only perform atomic file writes, holding the root
privilege for ``AUTH_CACHE_SECONDS`` (5 minutes).  Further changes inside
that window are served by the already-running helper, so the user is not
prompted again until the window closes.

Security properties:

* The helper never exposes a shell or an arbitrary command interface: it
  understands a single length-limited ``write`` request whose path and
  content are base64-encoded, so request data can never be interpreted as
  commands or options.
* The helper enforces the 5-minute deadline itself, independently of the
  client, and exits when it expires, when its stdin closes (GUI gone or
  crashed) or when it sees input that does not follow the protocol.
* Paths must be absolute; writes are atomic (temp file + ``os.replace``)
  and never follow a symlink at the target path.  Existing file modes are
  preserved.
* ``pkexec`` is invoked with absolute paths only, the helper runs with
  ``cwd=/`` and ``python -P`` so it never imports modules from an
  untrusted working directory, and the module is loaded from the package
  location of the process that requested authorization.
"""

from __future__ import annotations

import atexit
import base64
import binascii
import contextlib
import json
import logging
import os
import select
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from ..i18n import Translatable
from ..journal import JournalHandler, audited, journal_available

log = logging.getLogger(__name__)

#: ``journalctl -t btrfs-remote-backup-auth-helper`` shows what the root
#: helper did; the requesting GUI logs the same actions as user actions.
WORKER_IDENTIFIER = "btrfs-remote-backup-auth-helper"

AUTH_CACHE_SECONDS: float = 300.0  # 5 minutes
MAX_CONTENT_BYTES: int = 1_048_576  # largest payload accepted per request (1 MiB)
MAX_PATH_BYTES: int = 4096

_REQUEST_VERB = "write"
_SYSTEMCTL_VERB = "systemctl"
_RUN_VERB = "run"
_CHMOD_VERB = "chmod"
_VERIFY_VERB = "verify"

#: Read-only ``btrfs-remote-backup`` diagnostics the helper may run as root.
#: The configuration is root-owned, so these need elevation to produce a
#: meaningful report; nothing in this list changes state on the system.
RUN_SUBCOMMANDS = ("check", "config", "status")

_LAST_AUTH_TIME: float = 0.0
_HELPER: subprocess.Popen[str] | None = None
_LOCK = threading.Lock()


class _TransportError(Exception):
    """The privileged helper is gone or failed to answer."""


# ---- client side --------------------------------------------------------


def is_auth_valid(now: float | None = None) -> bool:
    """True while elevated privileges are cached.

    That means authorization was granted less than ``AUTH_CACHE_SECONDS``
    ago *and* the helper process still holding the root privileges is
    alive.
    """
    if _LAST_AUTH_TIME <= 0.0:
        return False
    now = time.time() if now is None else now
    if (now - _LAST_AUTH_TIME) >= AUTH_CACHE_SECONDS:
        return False
    return _HELPER is not None and _HELPER.poll() is None


def restart_daemon_service_privileged() -> str:
    """(Re)start and enable the daemon service through the privileged helper.

    A restart rather than a start: it also recovers a daemon that is alive but
    unreachable on D-Bus, and makes a running one load a changed configuration.
    """
    with audited("restart-daemon", unit="btrfs-remote-backup-daemon") as record:
        output = _restart_daemon_service_privileged()
        # The helper always answers "ok" with systemctl's output; judge the
        # outcome from the status it reports.
        if "Active: active" not in output:
            record.outcome = "not running"
        return output


def _restart_daemon_service_privileged() -> str:
    global _LAST_AUTH_TIME, _HELPER  # noqa: PLW0603

    request = f"{_SYSTEMCTL_VERB}\n"

    with _LOCK:
        helper = _HELPER
        if is_auth_valid() and helper is not None:
            try:
                return _request_systemctl(helper, request)
            except _TransportError:
                log.warning("privileged helper died; requesting new authorization")
                _stop_helper()

        _stop_helper()
        helper = _spawn_helper()
        _HELPER = helper
        try:
            output = _request_systemctl(helper, request)
        except _TransportError as exc:
            _stop_helper()
            raise PermissionError(
                Translatable(
                    "Could not restart backup service with administrator privileges: {error}",
                    error=exc,
                )
            ) from exc
        except PermissionError:
            _LAST_AUTH_TIME = time.time()
            raise
        _LAST_AUTH_TIME = time.time()
        log.debug("privileged authorization cached for %s seconds", AUTH_CACHE_SECONDS)
        return output


async def restart_daemon_and_connect(client: Any | None, attempts: int = 10) -> bool:
    """(Re)start and enable the daemon service, then connect ``client`` to it.

    The privileged restart blocks on the authorization prompt, so it runs in a
    worker thread.  Returns True once the client is connected.
    """
    import asyncio

    try:
        await asyncio.to_thread(restart_daemon_service_privileged)
    except Exception as exc:  # noqa: BLE001
        log.error("could not restart backup service: %s", exc)
        return False
    if client is None:
        return False
    for _ in range(attempts):
        await asyncio.sleep(0.5)
        try:
            await client.connect()
        except Exception:  # noqa: BLE001 - the service may still be starting
            continue
        if client.connected:
            return True
    return False


def _request_systemctl(helper: subprocess.Popen[str], request: str) -> str:
    if helper.stdin is None or helper.stdout is None:
        raise _TransportError("helper has no pipes")
    try:
        helper.stdin.write(request)
        helper.stdin.flush()
    except (BrokenPipeError, ValueError, OSError) as exc:
        raise _TransportError(f"privileged helper is gone ({exc})") from exc
    line = helper.stdout.readline()
    if not line:
        raise _TransportError(_helper_error(helper))
    status, _, message = line.rstrip("\n").partition(" ")
    if status != "ok":
        raise PermissionError(
            Translatable(
                "Could not manage daemon service with administrator privileges: {error}",
                error=message or Translatable("authorization failed"),
            )
        )
    if message:
        try:
            return base64.b64decode(message.encode("ascii")).decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            return message
    return ""


def run_command_privileged(subcommand: str) -> tuple[int, str]:
    """Run an allowlisted ``btrfs-remote-backup`` diagnostic as root.

    Used by the status window to run ``btrfs-remote-backup check`` and
    similar read-only commands that must read the root-owned configuration
    and query systemd.  Reuses the same cached authorization window as
    :func:`write_file_privileged`: one pkexec prompt, then free reuse for
    ``AUTH_CACHE_SECONDS``.  Returns ``(exit code, combined output)``.
    """
    global _LAST_AUTH_TIME, _HELPER  # noqa: PLW0603

    if subcommand not in RUN_SUBCOMMANDS:
        raise ValueError(f"command not allowed: {subcommand!r}")
    request = f"{_RUN_VERB} {subcommand}\n"

    with _LOCK:
        helper = _HELPER
        if is_auth_valid() and helper is not None:
            try:
                return _request_run(helper, request, subcommand)
            except _TransportError:
                log.warning("privileged helper died; requesting new authorization")
                _stop_helper()

        _stop_helper()
        helper = _spawn_helper()
        _HELPER = helper
        try:
            result = _request_run(helper, request, subcommand)
        except _TransportError as exc:
            _stop_helper()
            raise PermissionError(
                Translatable(
                    "Could not run btrfs-remote-backup {command} "
                    "with administrator privileges: {error}",
                    command=subcommand,
                    error=exc,
                )
            ) from exc
        except PermissionError:
            _LAST_AUTH_TIME = time.time()
            raise
        _LAST_AUTH_TIME = time.time()
        log.debug("privileged authorization cached for %s seconds", AUTH_CACHE_SECONDS)
        return result


def _request_run(
    helper: subprocess.Popen[str], request: str, subcommand: str
) -> tuple[int, str]:
    """Send one run request; decode the exit code and output from the reply."""
    if helper.stdin is None or helper.stdout is None:
        raise _TransportError("helper has no pipes")
    try:
        helper.stdin.write(request)
        helper.stdin.flush()
    except (BrokenPipeError, ValueError, OSError) as exc:
        raise _TransportError(f"privileged helper is gone ({exc})") from exc
    line = helper.stdout.readline()
    if not line:
        raise _TransportError(_helper_error(helper))
    status, _, message = line.rstrip("\n").partition(" ")
    if status != "ok":
        raise PermissionError(
            Translatable(
                "Could not run btrfs-remote-backup {command} "
                "with administrator privileges: {error}",
                command=subcommand,
                error=message or Translatable("authorization failed"),
            )
        )
    payload = ""
    if message:
        try:
            payload = base64.b64decode(message.encode("ascii")).decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            payload = message
    returncode_text, _, output = payload.partition("\n")
    try:
        returncode = int(returncode_text)
    except ValueError:
        returncode, output = 1, payload
    return returncode, output


def write_file_privileged(path_str: str, content: str) -> None:
    """Write ``content`` to ``path_str``, prompting for admin rights at most
    once per ``AUTH_CACHE_SECONDS`` window.

    A direct (non-elevated) write is attempted first; when root is actually
    required the cached authorization is reused, and only when nothing is
    cached does ``pkexec`` prompt the user.  A successful prompt keeps the
    privileges alive for 5 minutes via a long-lived helper process.
    """
    # Audit before the unprivileged shortcut, so every write is recorded.
    size = len(content.encode("utf-8"))
    with audited("write-file", path=path_str, bytes=size) as record:
        if _direct_write(path_str, content):
            return
        record.details["elevated"] = True
        _write_file_elevated(path_str, content)


def _write_file_elevated(path_str: str, content: str) -> None:
    global _LAST_AUTH_TIME, _HELPER  # noqa: PLW0603

    request = _encode_request(path_str, content)

    with _LOCK:
        helper = _HELPER
        if is_auth_valid() and helper is not None:
            try:
                _request_write(helper, request, path_str)
                return
            except _TransportError:
                log.warning("privileged helper died; requesting new authorization")
                _stop_helper()

        _stop_helper()  # drop any stale state before re-authorizing
        helper = _spawn_helper()  # one pkexec prompt
        _HELPER = helper
        try:
            _request_write(helper, request, path_str)
        except _TransportError as exc:
            _stop_helper()
            raise PermissionError(
                Translatable(
                    "Could not write {path} with administrator privileges: {error}",
                    path=path_str,
                    error=exc,
                )
            ) from exc
        except PermissionError:
            # Authorization did succeed; the helper refused the request
            # itself, so keep the cached privileges for the next attempt.
            _LAST_AUTH_TIME = time.time()
            raise
        _LAST_AUTH_TIME = time.time()
        log.debug("privileged authorization cached for %s seconds", AUTH_CACHE_SECONDS)


def chmod_file_privileged(path_str: str, mode: int) -> None:
    """Set ``path_str``'s permissions, prompting for admin rights at most
    once per ``AUTH_CACHE_SECONDS`` window.

    Used to secure SSH key material that was created by an elevated run and
    is owned by root inside a user session.  A direct chmod is attempted
    first; root is requested only when the file really needs it.
    """
    with audited("chmod-file", path=path_str, mode=f"{mode:o}"):
        _chmod_file_privileged(path_str, mode)


def _chmod_file_privileged(path_str: str, mode: int) -> None:
    global _LAST_AUTH_TIME, _HELPER  # noqa: PLW0603

    if not 0 <= mode <= 0o777:
        raise ValueError(f"invalid mode: {mode:o}")
    try:
        os.chmod(path_str, mode)
        return
    except PermissionError:
        pass
    except FileNotFoundError:
        raise
    request = f"{_CHMOD_VERB} {_encode_path_token(path_str)} {mode:o}\n"

    with _LOCK:
        helper = _HELPER
        if is_auth_valid() and helper is not None:
            try:
                _request_simple(helper, request, path_str)
                return
            except _TransportError:
                log.warning("privileged helper died; requesting new authorization")
                _stop_helper()

        _stop_helper()
        helper = _spawn_helper()
        _HELPER = helper
        try:
            _request_simple(helper, request, path_str)
        except _TransportError as exc:
            _stop_helper()
            raise PermissionError(
                Translatable(
                    "Could not chmod {path} with administrator privileges: {error}",
                    path=path_str,
                    error=exc,
                )
            ) from exc
        except PermissionError:
            _LAST_AUTH_TIME = time.time()
            raise
        _LAST_AUTH_TIME = time.time()
        log.debug("privileged authorization cached for %s seconds", AUTH_CACHE_SECONDS)


def verify_destination_privileged(fields: dict[str, object]) -> None:
    """Run the destination connection check as root; raise with the cause.

    The runtime SSH key is root-owned (0600), so a user-session GUI cannot
    use it.  The check therefore runs in the privileged helper, exactly like
    the daemon will use the key.  ``fields`` are the destination values; they
    travel as one base64 JSON token.
    """
    global _LAST_AUTH_TIME, _HELPER  # noqa: PLW0603

    token = base64.b64encode(json.dumps(fields).encode("utf-8")).decode("ascii")
    request = f"{_VERIFY_VERB} {token}\n"

    with _LOCK:
        helper = _HELPER
        result: tuple[int, str] | None = None
        if is_auth_valid() and helper is not None:
            try:
                result = _request_run(helper, request, "destination check")
            except _TransportError:
                log.warning("privileged helper died; requesting new authorization")
                _stop_helper()
        if result is None:
            _stop_helper()
            helper = _spawn_helper()
            _HELPER = helper
            try:
                result = _request_run(helper, request, "destination check")
            except _TransportError as exc:
                _stop_helper()
                raise PermissionError(
                    Translatable(
                        "Could not check the destination with administrator privileges: {error}",
                        error=exc,
                    )
                ) from exc
            except PermissionError:
                _LAST_AUTH_TIME = time.time()
                raise
            _LAST_AUTH_TIME = time.time()
    returncode, output = result
    if returncode != 0:
        raise RuntimeError(output.strip() or "destination check failed")


def _encode_path_token(path_str: str) -> str:
    """Encode one path as a protocol token."""
    path_bytes = path_str.encode("utf-8")
    if len(path_bytes) > MAX_PATH_BYTES:
        raise ValueError(f"path too long: {len(path_bytes)} bytes")
    return base64.b64encode(path_bytes).decode("ascii")


def _encode_request(path_str: str, content: str) -> str:
    """Frame one write request as a single protocol line."""
    data = content.encode("utf-8")
    if len(data) > MAX_CONTENT_BYTES:
        raise ValueError(
            f"content too large: {len(data)} bytes exceeds {MAX_CONTENT_BYTES}"
        )
    path_bytes = path_str.encode("utf-8")
    if len(path_bytes) > MAX_PATH_BYTES:
        raise ValueError(f"path too long: {len(path_bytes)} bytes")
    path_token = base64.b64encode(path_bytes).decode("ascii")
    body = base64.b64encode(data).decode("ascii")
    return f"{_REQUEST_VERB} {path_token} {body}\n"


def _direct_write(path_str: str, content: str) -> bool:
    """Write without elevation when permissions allow it; False if root is
    required."""
    try:
        _atomic_write(path_str, content.encode("utf-8"))
        return True
    except PermissionError:
        return False


def _worker_command() -> list[str]:
    """Build the ``pkexec`` command that starts the privileged helper."""
    pkexec = shutil.which("pkexec")
    if not pkexec:
        raise PermissionError(
            Translatable("pkexec not found; Polkit is required for administrator privileges")
        )
    env_bin = shutil.which("env") or "/usr/bin/env"
    python = sys.executable or shutil.which("python3") or "/usr/bin/python3"
    package_root = Path(__file__).resolve().parents[2]
    return [
        pkexec,
        env_bin,
        f"PYTHONPATH={package_root}",  # load *this* package, not whatever is on disk
        python,
        "-P",  # never prepend the (untrusted) working directory to sys.path
        "-m",
        "btrfs_remote_backup.gui.auth_helper",
        "--worker",
    ]


def _spawn_helper() -> subprocess.Popen[str]:
    """Prompt once via pkexec and start the long-lived helper process."""
    cmd = _worker_command()
    log.debug("requesting privileged helper: %s", cmd)
    try:
        return subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=os.sep,  # never import the helper from an untrusted cwd
        )
    except FileNotFoundError as exc:
        raise PermissionError(
            Translatable("Cannot launch the privileged helper: {error}", error=exc)
        ) from exc


def _request_write(helper: subprocess.Popen[str], request: str, path_str: str) -> None:
    """Send one write request to the helper and validate its response."""
    if helper.stdin is None or helper.stdout is None:
        raise _TransportError("helper has no pipes")
    try:
        helper.stdin.write(request)
        helper.stdin.flush()
    except (BrokenPipeError, ValueError, OSError) as exc:
        raise _TransportError(f"privileged helper is gone ({exc})") from exc
    line = helper.stdout.readline()
    if not line:
        raise _TransportError(_helper_error(helper))
    status, _, message = line.rstrip("\n").partition(" ")
    if status != "ok":
        raise PermissionError(
            Translatable(
                "Could not write {path} with administrator privileges: {error}",
                path=path_str,
                error=message or Translatable("authorization failed"),
            )
        )


def _request_simple(helper: subprocess.Popen[str], request: str, path_str: str) -> None:
    """Send one chmod request for ``path_str`` and require an ``ok`` reply."""
    if helper.stdin is None or helper.stdout is None:
        raise _TransportError("helper has no pipes")
    try:
        helper.stdin.write(request)
        helper.stdin.flush()
    except (BrokenPipeError, ValueError, OSError) as exc:
        raise _TransportError(f"privileged helper is gone ({exc})") from exc
    line = helper.stdout.readline()
    if not line:
        raise _TransportError(_helper_error(helper))
    status, _, message = line.rstrip("\n").partition(" ")
    if status != "ok":
        raise PermissionError(
            Translatable(
                "Could not chmod {path} with administrator privileges: {error}",
                path=path_str,
                error=message or Translatable("authorization failed"),
            )
        )


def _helper_error(helper: subprocess.Popen[str]) -> str:
    """Best-effort diagnostics from a helper that exited without answering."""
    try:
        helper.wait(timeout=5)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            helper.kill()
    detail = ""
    if helper.stderr is not None:
        with contextlib.suppress(OSError, ValueError):
            detail = helper.stderr.read().strip()
    return detail or "administrator authorization failed or helper exited unexpectedly"


def _stop_helper() -> None:
    """Terminate the privileged helper and forget cached authorization."""
    global _HELPER, _LAST_AUTH_TIME  # noqa: PLW0603
    helper, _HELPER = _HELPER, None
    _LAST_AUTH_TIME = 0.0
    if helper is None:
        return
    with contextlib.suppress(OSError, ValueError):
        if helper.stdin is not None:
            helper.stdin.close()  # EOF lets the helper exit on its own
    if helper.poll() is None:
        with contextlib.suppress(OSError):
            helper.terminate()
        try:
            helper.wait(timeout=2)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                helper.kill()
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                helper.wait(timeout=2)
    for stream in (helper.stdin, helper.stdout, helper.stderr):
        if stream is not None:
            with contextlib.suppress(OSError, ValueError):
                stream.close()


atexit.register(_stop_helper)


# ---- privileged worker side ---------------------------------------------


def _atomic_write(path_str: str, data: bytes) -> None:
    """Atomically replace ``path_str`` with ``data``.

    The replacement happens via a temporary file in the same directory and
    ``os.replace``: readers never observe partial content, and a symlink at
    the target path is replaced rather than followed.  Existing file modes
    are preserved.
    """
    directory = os.path.dirname(path_str) or os.curdir
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".btrfs-remote-backup-")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, _target_mode(path_str))
        os.replace(tmp_path, path_str)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        raise


def _target_mode(path_str: str) -> int:
    """Keep the mode of an existing regular file; 0644 for new files."""
    try:
        st = os.stat(path_str, follow_symlinks=False)
    except OSError:
        return 0o644
    if stat.S_ISREG(st.st_mode):
        return stat.S_IMODE(st.st_mode)
    return 0o644


def _worker_main(argv: list[str] | None = None) -> int:
    """Entry point for the pkexec-spawned privileged helper."""
    argv = sys.argv[1:] if argv is None else argv
    if argv != ["--worker"]:
        sys.stderr.write("usage: btrfs_remote_backup.gui.auth_helper --worker\n")
        return 2
    if os.geteuid() != 0:
        sys.stderr.write("auth helper refused: not running as root\n")
        return 1
    try:
        stdin_fd = sys.stdin.fileno()
        stdout_fd = sys.stdout.fileno()
    except (AttributeError, OSError, ValueError):
        sys.stderr.write("auth helper: stdio file descriptors unavailable\n")
        return 1
    _setup_worker_logging()
    log.info("privileged helper started for %s", _requesting_user())
    deadline = time.time() + AUTH_CACHE_SECONDS
    return _serve(stdin_fd, stdout_fd, deadline)


def _setup_worker_logging() -> None:
    """Log the root helper's actions to the journal only.

    stderr is a pipe the GUI reads only after the helper exited; writing to
    it while serving could fill the pipe and block the helper.
    """
    root = logging.getLogger()
    root.handlers.clear()
    if journal_available():
        root.addHandler(JournalHandler(WORKER_IDENTIFIER))
    else:
        root.addHandler(logging.NullHandler())
    root.setLevel(logging.INFO)


def _requesting_user() -> str:
    """The desktop user who authorized this helper via pkexec."""
    uid = os.environ.get("PKEXEC_UID", "")
    if uid.isdigit():
        try:
            import pwd

            return pwd.getpwuid(int(uid)).pw_name
        except KeyError:
            return f"uid {uid}"
    return "unknown user"


def _serve(stdin_fd: int, stdout_fd: int, deadline: float) -> int:
    """Serve write requests from ``stdin_fd`` until the deadline passes, the
    client disconnects or a protocol violation occurs.  Returns the exit
    code for the worker."""
    buffer = b""
    max_line = _max_line_bytes()
    while True:
        remaining = deadline - time.time()
        if remaining <= 0:
            return 0
        try:
            readable, _, _ = select.select([stdin_fd], [], [], remaining)
        except InterruptedError:
            continue
        except OSError:
            return 1
        if not readable:
            return 0  # the 5-minute authorization window has passed
        try:
            chunk = os.read(stdin_fd, 65536)
        except OSError:
            return 1
        if not chunk:
            return 0  # client is gone; stop holding root privileges
        buffer += chunk
        if b"\n" not in buffer and len(buffer) > max_line:
            _respond(stdout_fd, "err request too large")
            return 1
        while b"\n" in buffer:
            raw, buffer = buffer.split(b"\n", 1)
            if len(raw) > max_line:
                _respond(stdout_fd, "err request too large")
                return 1
            if not _handle_request(raw, stdout_fd):
                return 1
            if time.time() >= deadline:
                return 0  # never accept a request past the deadline


def _handle_request(raw: bytes, stdout_fd: int) -> bool:
    """Handle one request line; False means protocol violation (exit)."""
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError:
        _respond(stdout_fd, "err protocol: request is not ASCII")
        return False
    parts = text.split(" ")
    if len(parts) == 1 and parts[0] == _SYSTEMCTL_VERB:
        return _handle_systemctl_request(stdout_fd)
    if len(parts) == 2 and parts[0] == _RUN_VERB:
        return _handle_run_request(parts[1], stdout_fd)
    if len(parts) == 2 and parts[0] == _VERIFY_VERB:
        return _handle_verify_request(parts[1], stdout_fd)
    if len(parts) == 3 and parts[0] == _CHMOD_VERB:
        return _handle_chmod_request(parts[1], parts[2], stdout_fd)
    if len(parts) != 3 or parts[0] != _REQUEST_VERB:
        _respond(stdout_fd, "err protocol: unsupported request")
        return False
    try:
        path_str = base64.b64decode(parts[1], validate=True).decode("utf-8")
        data = base64.b64decode(parts[2], validate=True)
    except (binascii.Error, UnicodeDecodeError, ValueError):
        _respond(stdout_fd, "err protocol: invalid encoding")
        return False
    if (
        not os.path.isabs(path_str)
        or "\0" in path_str
        or len(path_str.encode("utf-8")) > MAX_PATH_BYTES
    ):
        _respond(stdout_fd, "err invalid path")
        return True
    if len(data) > MAX_CONTENT_BYTES:
        _respond(stdout_fd, "err content too large")
        return True
    try:
        _atomic_write(path_str, data)
    except OSError as exc:
        log.warning("write of %s for %s failed: %s", path_str, _requesting_user(), exc)
        _respond(stdout_fd, f"err write failed: {exc}")
        return True
    log.info("wrote %s (%d bytes) for %s", path_str, len(data), _requesting_user())
    _respond(stdout_fd, "ok")
    return True


def _handle_run_request(subcommand: str, stdout_fd: int) -> bool:
    """Run one allowlisted read-only diagnostic and reply with its output.

    The subcommand is matched against :data:`RUN_SUBCOMMANDS` verbatim -- no
    arguments, no paths, no shell -- and executed through the same package
    that shipped the helper.  The reply payload is ``<exit code>\\n<output>``.
    """
    if subcommand not in RUN_SUBCOMMANDS:
        log.warning("refused to run %r for %s", subcommand, _requesting_user())
        _respond(stdout_fd, "err command not allowed")
        return True
    log.info("running btrfs-remote-backup %s for %s", subcommand, _requesting_user())
    package_root = str(Path(__file__).resolve().parents[2])
    env = dict(os.environ, PYTHONPATH=package_root)
    cmd = [sys.executable, "-P", "-m", "btrfs_remote_backup.cli", subcommand]
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
            env=env,
            cwd=os.sep,
        )
    except Exception as exc:  # noqa: BLE001
        _respond(stdout_fd, f"err run failed: {exc}")
        return True
    output = "\n".join(
        part
        for part in ((res.stdout or "").strip(), (res.stderr or "").strip())
        if part
    )
    payload = f"{res.returncode}\n{output}"
    b64_out = base64.b64encode(payload.encode("utf-8")).decode("ascii")
    _respond(stdout_fd, f"ok {b64_out}")
    return True


def _handle_verify_request(token: str, stdout_fd: int) -> bool:
    """Check one SSH destination with root's view of the runtime key.

    The token is base64 JSON with the destination fields only; nothing in it
    is executed -- it is turned into a ``Destination`` and probed with the
    regular receiver HELLO request.  The reply is ``<exit code>\\n<output>``.
    """
    try:
        fields = json.loads(base64.b64decode(token, validate=True).decode("utf-8"))
        if not isinstance(fields, dict):
            raise ValueError("not an object")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        _respond(stdout_fd, "err protocol: invalid encoding")
        return False
    try:
        from ..config import Destination
        from ..core.setup import test_destination_connection

        def path_or_none(value: object) -> Path | None:
            return Path(str(value)) if value else None

        destination = Destination(
            type="ssh",
            path=Path(str(fields.get("path") or "/")),
            host=str(fields.get("host") or "") or None,
            port=int(fields.get("port") or 22),
            user=str(fields.get("user") or "") or None,
            key=path_or_none(fields.get("key")),
            known_hosts=path_or_none(fields.get("known_hosts")),
        )
        log.info(
            "checking destination %s@%s:%s for %s",
            destination.user, destination.host, destination.path, _requesting_user(),
        )
        test_destination_connection(destination)
        code, output = 0, "OK"
    except Exception as exc:  # noqa: BLE001 - the cause is reported to the client
        code, output = 1, str(exc)
    payload = f"{code}\n{output}"
    b64_out = base64.b64encode(payload.encode("utf-8")).decode("ascii")
    _respond(stdout_fd, f"ok {b64_out}")
    return True


def _handle_chmod_request(path_token: str, mode_text: str, stdout_fd: int) -> bool:
    """Set permissions on one absolute path; refusals are replies, not exits."""
    try:
        path_str = base64.b64decode(path_token, validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        _respond(stdout_fd, "err protocol: invalid encoding")
        return False
    if (
        not os.path.isabs(path_str)
        or "\0" in path_str
        or len(path_str.encode("utf-8")) > MAX_PATH_BYTES
    ):
        _respond(stdout_fd, "err invalid path")
        return True
    try:
        mode = int(mode_text, 8)
    except ValueError:
        _respond(stdout_fd, "err invalid mode")
        return True
    if not 0 <= mode <= 0o777:
        _respond(stdout_fd, "err invalid mode")
        return True
    try:
        os.chmod(path_str, mode)
    except OSError as exc:
        log.warning("chmod %o %s for %s failed: %s", mode, path_str, _requesting_user(), exc)
        _respond(stdout_fd, f"err chmod failed: {exc}")
        return True
    log.info("chmod %o %s for %s", mode, path_str, _requesting_user())
    _respond(stdout_fd, "ok")
    return True


def _handle_systemctl_request(stdout_fd: int) -> bool:
    """Run systemctl daemon-reload, enable, restart, and status for the daemon."""
    unit = "btrfs-remote-backup-daemon"
    log.info("enabling and restarting %s for %s", unit, _requesting_user())
    commands = [
        ["systemctl", "daemon-reload"],
        ["systemctl", "enable", unit],
        ["systemctl", "restart", unit],
        ["systemctl", "status", unit],
    ]
    output_lines: list[str] = []
    for cmd in commands:
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=15, check=False)
            output_lines.append(f"$ {' '.join(cmd)}")
            if res.stdout:
                output_lines.append(res.stdout.strip())
            if res.stderr:
                output_lines.append(res.stderr.strip())
        except Exception as exc:  # noqa: BLE001
            output_lines.append(f"$ {' '.join(cmd)} failed: {exc}")

    out_text = "\n".join(output_lines)
    b64_out = base64.b64encode(out_text.encode("utf-8")).decode("ascii")
    _respond(stdout_fd, f"ok {b64_out}")
    return True


def _max_line_bytes() -> int:
    """Upper bound for one protocol line, derived from the payload caps."""
    return 2 * (MAX_CONTENT_BYTES + MAX_PATH_BYTES) + 64


def _respond(stdout_fd: int, message: str) -> None:
    """Write one response line without ever blocking forever."""
    data = (message + "\n").encode("utf-8", "replace")
    while data:
        try:
            written = os.write(stdout_fd, data)
        except OSError:
            return  # client is gone
        data = data[written:]


if __name__ == "__main__":
    sys.exit(_worker_main())
