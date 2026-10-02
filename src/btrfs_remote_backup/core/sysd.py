"""Lightweight helpers for querying systemd state from user-space tools.

Used by the GUI tray and status window to surface diagnostic detail when
the btrfs-remote-backup daemon service fails to start (e.g. status=203/EXEC
after an upgrade that replaced the console_script entry point).  Kept
deliberately dependency-free: we shell out to ``systemctl`` and
``journalctl``, which are present on every target system.
"""
from __future__ import annotations

import logging
import shutil
import subprocess
from pathlib import Path

log = logging.getLogger(__name__)

UNIT = "btrfs-remote-backup-daemon.service"


def _run(cmd: list[str], timeout: float = 5.0) -> tuple[int, str, str]:
    try:
        r = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, check=False
        )
        return r.returncode, r.stdout, r.stderr
    except FileNotFoundError:
        return 127, "", f"{cmd[0]} not found"
    except subprocess.TimeoutExpired:
        return 124, "", f"{' '.join(cmd)} timed out"
    except Exception as exc:  # noqa: BLE001
        return 1, "", str(exc)


def daemon_diagnostic() -> str:
    """Return a multi-line diagnostic report for the daemon service.

    Includes systemd ActiveState/SubState/ExecMainStatus, whether the
    ExecStart binary exists (the most common cause of status=203/EXEC),
    the installed unit file path, and the tail of the journal.  Never
    raises; failures are rendered into the report.
    """
    lines: list[str] = []

    rc, out, err = _run(
        [
            "systemctl", "show", UNIT,
            "--property=ActiveState,SubState,ExecMainStatus,"
            "ExecMainCode,FragmentPath,ExecStart,LoadState",
        ]
    )
    if rc != 0:
        lines.append(f"systemctl show failed (rc={rc}): {err.strip()}")
        return "\n".join(lines)
    props: dict[str, str] = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            props[k] = v
    lines.append(
        f"systemd: LoadState={props.get('LoadState', '?')} "
        f"ActiveState={props.get('ActiveState', '?')} "
        f"SubState={props.get('SubState', '?')} "
        f"ExecMainStatus={props.get('ExecMainStatus', '?')} "
        f"ExecMainCode={props.get('ExecMainCode', '?')}"
    )
    frag = props.get("FragmentPath", "")
    if frag:
        lines.append(f"Unit file: {frag}")
    exec_start = props.get("ExecStart", "")
    argv0 = _parse_execstart_binary(exec_start)
    if argv0:
        exists = Path(argv0).exists()
        if exists:
            lines.append(f"ExecStart binary: {argv0} (exists)")
        else:
            which = shutil.which("btrfs-remote-backup-daemon")
            lines.append(
                f"ExecStart binary: {argv0} (MISSING — this causes status=203/EXEC)"
            )
            lines.append(
                f"btrfs-remote-backup-daemon on PATH: {which or 'NOT FOUND'}"
            )
            if which and which != argv0:
                lines.append(
                    f"Path mismatch: unit file points at {argv0} but the "
                    f"binary is installed at {which}. Fix the ExecStart= line "
                    f"in {frag} to point at {which}, or re-run "
                    "`sudo ./install.sh` to regenerate the unit file."
                )
            else:
                lines.append(
                    "Fix: re-run `sudo ./install.sh` (or `pip install --upgrade .`) "
                    "from the source tree, then `sudo systemctl daemon-reload` "
                    "and `sudo systemctl restart btrfs-remote-backup-daemon`."
                )
    else:
        lines.append(f"ExecStart (raw): {exec_start!r}")

    rc, out, err = _run(
        ["journalctl", "-u", UNIT, "-n", "15", "--no-pager", "-q"]
    )
    tail = (out or "").strip()
    if tail:
        lines.append("Recent journal (journalctl -u btrfs-remote-backup-daemon -n 15):")
        lines.append(tail)
    elif err:
        lines.append(f"(could not read journal: {err.strip()})")
    return "\n".join(lines)


def _parse_execstart_binary(exec_start: str) -> str:
    """Extract argv[0] from systemd's ExecStart property.

    Newer systemd versions emit a structured form::

        { path=/usr/local/bin/btrfs-remote-backup-daemon ;
          argv[]=btrfs-remote-backup-daemon ; ... }

    Older ones emit the legacy space-delimited form::

        "/usr/local/bin/btrfs-remote-backup-daemon" "--foo"

    Prefix characters ('!', '+', '-', ':', '@') may also precede the path.
    Returns "" on parse failure.
    """
    s = exec_start.strip()
    if not s:
        return ""
    if s.startswith("{"):
        # Structured form: look for " path=..."
        import re
        m = re.search(r"(?:^|[;\s])path=([^;}]+)", s)
        if m:
            return m.group(1).strip().strip('"')
        return ""
    # Legacy form: first whitespace-delimited token, with quotes stripped.
    first = s.split(None, 1)[0]
    first = first.strip().strip('"')
    first = first.lstrip("!+-:@")
    return first


def log_daemon_diagnostic(level: int = logging.WARNING) -> None:
    """Log the diagnostic report; convenient for the CLI and tray."""
    try:
        diag = daemon_diagnostic()
    except Exception as exc:  # noqa: BLE001
        log.log(level, "could not collect daemon diagnostics: %s", exc)
        return
    log.log(level, "daemon diagnostics:\n%s", diag)
