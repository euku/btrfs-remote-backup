"""Privileged file execution helper with caching."""

from __future__ import annotations

import logging
import subprocess
import time

log = logging.getLogger(__name__)

_LAST_AUTH_TIME: float = 0.0
AUTH_CACHE_SECONDS: float = 300.0  # 5 minutes


def is_auth_valid(now: float | None = None) -> bool:
    """True if elevated privileges were granted within the last 5 minutes."""
    now = now or time.time()
    return (now - _LAST_AUTH_TIME) < AUTH_CACHE_SECONDS


def write_file_privileged(path_str: str, content: str) -> None:
    """Write content to path_str using pkexec or sudo tee.

    Refreshes authorization cache on success for 5 minutes.
    """
    global _LAST_AUTH_TIME  # noqa: PLW0603

    # Check if we can write without elevation (e.g. running as root)
    try:
        from pathlib import Path

        p = Path(path_str)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(content, encoding="utf-8")
        import os

        os.replace(tmp, p)
        _LAST_AUTH_TIME = time.time()
        return
    except PermissionError:
        pass

    cmd = ["pkexec", "tee", path_str]
    res = subprocess.run(
        cmd, input=content, text=True, capture_output=True, check=False
    )
    if res.returncode != 0:
        err_msg = res.stderr.strip() or "Authorization failed"
        raise PermissionError(
            f"Could not write {path_str} with administrator privileges: {err_msg}"
        )

    _LAST_AUTH_TIME = time.time()
