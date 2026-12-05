"""Helpers for S3: the installed daemon, its D-Bus API and a real seat session.

``install.sh`` has installed the units, D-Bus policy and polkit actions in the
VM.  Calls go through ``busctl`` exactly as a client process would make them:
as root, as ``bob`` (an ordinary user without a session) or as ``alice`` from
inside her active autologin session on tty1 (see :class:`SessionAgent`).
"""

from __future__ import annotations

import json
import os
import shlex
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from systemtest_lib import run, wait_for

BUS_NAME = "io.github.euku.BtrfsRemoteBackup1"
OBJECT_PATH = "/io/github/euku/BtrfsRemoteBackup1"
INTERFACE = "io.github.euku.BtrfsRemoteBackup1"
DAEMON = "btrfs-remote-backup-daemon.service"
TRIGGER = "btrfs-remote-backup.service"
TIMER = "btrfs-remote-backup.timer"
CONFIG = Path("/etc/btrfs-remote-backup/config.toml")
STATE_DIR = Path("/var/lib/btrfs-remote-backup")
AUDIT_MESSAGE_ID = "6b1f2c3a9d7e4f8a8c5b0e2d4a7f9c13"


@dataclass
class CallResult:
    ok: bool
    data: object
    error: str


def busctl_argv(method: str, signature: str = "", *args: object) -> list[str]:
    argv = ["busctl", "--system", "--json=short", "call", BUS_NAME, OBJECT_PATH, INTERFACE,
            method]
    if signature:
        argv.append(signature)
        argv.extend(str(arg) for arg in args)
    return argv


def parse_call(returncode: int, stdout: str, stderr: str) -> CallResult:
    if returncode != 0:
        return CallResult(False, None, (stderr or stdout).strip())
    data = json.loads(stdout)["data"] if stdout.strip() else None
    if isinstance(data, list) and len(data) == 1:
        data = data[0]
    return CallResult(True, data, "")


def call(method: str, signature: str = "", *args: object, user: str | None = None) -> CallResult:
    """Call a daemon method as root, or as ``user`` outside any session."""
    argv = busctl_argv(method, signature, *args)
    if user is not None:
        argv = ["runuser", "-u", user, "--", *argv]
    result = run(argv, check=False, timeout=120)
    return parse_call(result.returncode, result.stdout, result.stderr)


def status() -> dict[str, str]:
    result = call("GetStatus")
    assert result.ok, result.error
    return result.data


def runs(limit: int = 50) -> list[dict[str, str]]:
    result = call("ListRuns", "i", limit)
    assert result.ok, result.error
    return list(reversed(result.data))


def wait_until_idle(timeout: float = 300) -> dict[str, str]:
    def idle():
        current = status()
        return current if current.get("state") not in ("running",) else None

    time.sleep(0.5)
    return wait_for(idle, timeout=timeout, interval=0.5, what="the daemon to finish")


def wait_for_runs(count: int, timeout: float = 300) -> list[dict[str, str]]:
    def finished():
        history = runs()
        done = [r for r in history if r["finished"]]
        return history if len(done) >= count and status()["state"] != "running" else None

    return wait_for(finished, timeout=timeout, interval=0.5, what=f"{count} finished runs")


def daemon_reachable() -> bool:
    return run(busctl_argv("GetStatus"), check=False).returncode == 0


def restart_daemon() -> None:
    run(["systemctl", "restart", DAEMON])
    wait_for(daemon_reachable, timeout=60, what="the daemon on the system bus")


def wait_for_schedule_sync(timeout: float = 60) -> None:
    """Wait until the running daemon has applied its schedule to the timer.

    The daemon does that in the background after it starts.  A test that
    starts or stops the timer itself must not race with it: a late
    ``disable --now`` would stop the timer the test just started.
    """
    invocation = unit_property(DAEMON, "InvocationID")

    def synced() -> bool:
        return any(
            "schedule applied" in str(entry.get("MESSAGE", ""))
            or "automatic backups are not scheduled" in str(entry.get("MESSAGE", ""))
            for entry in journal(f"_SYSTEMD_INVOCATION_ID={invocation}")
        )

    wait_for(synced, timeout=timeout, what="the daemon to apply its schedule")


def unit_property(unit: str, name: str) -> str:
    return run(["systemctl", "show", "-P", name, unit]).stdout.strip()


def journal(*selectors: str, since: str | None = None) -> list[dict]:
    argv = ["journalctl", "--no-pager", "-o", "json", *selectors]
    if since:
        argv += ["--since", since]
    output = run(argv, check=False).stdout
    return [json.loads(line) for line in output.splitlines() if line.strip()]


class SessionAgent:
    """Runs commands as alice inside her active local seat session.

    polkit's ``allow_active`` only applies to processes in an active local
    session; SSH or ``su`` sessions are inactive, and a test-only polkit rule
    would defeat the test.  So alice autologins on tty1 (set up in the image)
    and her login shell executes this agent, which runs request files that
    root drops into a directory only alice and root can reach.
    """

    DIR = Path("/run/brb-session-agent")
    SCRIPT = Path("/usr/local/libexec/brb-session-agent")

    def __init__(self, user: str = "alice") -> None:
        self.user = user

    def install(self) -> None:
        self.SCRIPT.write_text(
            "#!/bin/bash\n"
            "# Executes request files inside this login session (system tests only).\n"
            f"dir={self.DIR}\n"
            "while true; do\n"
            '  for req in "$dir"/*.req; do\n'
            '    [ -e "$req" ] || continue\n'
            '    base=${req%.req}\n'
            '    bash "$req" > "$base.out" 2> "$base.err"\n'
            '    echo $? > "$base.rc.tmp" && mv "$base.rc.tmp" "$base.rc"\n'
            '    rm -f "$req"\n'
            "  done\n"
            "  sleep 0.2\n"
            "done\n"
        )
        self.SCRIPT.chmod(0o755)
        self.DIR.mkdir(exist_ok=True)
        run(["chown", f"{self.user}:{self.user}", self.DIR])
        self.DIR.chmod(0o700)
        profile = Path(f"/home/{self.user}/.bash_profile")
        profile.write_text(
            '[ -f ~/.profile ] && . ~/.profile\n'
            f'[ "$(tty)" = /dev/tty1 ] && exec {self.SCRIPT}\n'
        )
        run(["chown", f"{self.user}:{self.user}", profile])
        # Log in again so the new profile starts the agent.
        run(["loginctl", "terminate-user", self.user], check=False)
        run(["systemctl", "restart", "getty@tty1.service"])
        wait_for(lambda: self.run_shell("true", timeout=5) is not None,
                 timeout=60, what="the session agent")

    def run_shell(self, script: str, timeout: float = 120) -> tuple[int, str, str] | None:
        """Run ``script`` in the session; ``None`` if the agent did not answer."""
        name = uuid.uuid4().hex
        request = self.DIR / f"{name}.req"
        tmp = self.DIR / f"{name}.tmp"
        tmp.write_text(script + "\n")
        os.chown(tmp, *_ids(self.user))
        tmp.rename(request)
        rc = self.DIR / f"{name}.rc"
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if rc.exists():
                out = (self.DIR / f"{name}.out").read_text()
                err = (self.DIR / f"{name}.err").read_text()
                code = int(rc.read_text())
                for suffix in (".rc", ".out", ".err"):
                    (self.DIR / f"{name}{suffix}").unlink(missing_ok=True)
                return code, out, err
            time.sleep(0.1)
        request.unlink(missing_ok=True)
        return None

    def call(self, method: str, signature: str = "", *args: object) -> CallResult:
        answer = self.run_shell(shlex.join(busctl_argv(method, signature, *args)))
        assert answer is not None, "the session agent did not answer"
        return parse_call(*answer)

    def session_properties(self) -> dict[str, str]:
        answer = self.run_shell(
            'loginctl show-session "$XDG_SESSION_ID" -p Active -p Class -p Seat -p Remote'
        )
        assert answer is not None and answer[0] == 0, answer
        return dict(line.split("=", 1) for line in answer[1].splitlines() if "=" in line)


def _ids(user: str) -> tuple[int, int]:
    import pwd

    entry = pwd.getpwnam(user)
    return entry.pw_uid, entry.pw_gid
