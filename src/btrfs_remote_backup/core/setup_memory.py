"""Remember the values of the last remote setup run.

The Remote Setup Wizard and ``btrfs-remote-backup setup`` are run more than
once (after fixing a failure, when moving the backup disk, ...).  The values
typed last are kept in a small per-user JSON file and offered as defaults the
next time.  Only the fields in :data:`REMEMBERED_FIELDS` are stored -- never a
password, passphrase or key material, only key *paths*.

Everything here is best effort: a missing, unreadable or unwritable file
never makes a setup fail.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

#: The fields that are remembered between runs.  Secrets are never listed.
REMEMBERED_FIELDS = ("host", "port", "user", "path", "key", "admin_user", "admin_key")

_FILE_NAME = "last-remote-setup.json"


def _sudo_ids() -> tuple[int, int] | None:
    """UID/GID of the interactive user when running under ``sudo``."""
    if os.geteuid() != 0:
        return None
    try:
        return int(os.environ["SUDO_UID"]), int(os.environ["SUDO_GID"])
    except (KeyError, ValueError):
        return None


def memory_path() -> Path:
    """Per-user location of the remembered setup values.

    Under ``sudo`` the interactive user's configuration directory is used, so
    the CLI (run as root) and the GUI (run as the user) share one file.
    """
    sudo_user = os.environ.get("SUDO_USER")
    if sudo_user and os.geteuid() == 0:
        try:
            import pwd

            home = Path(pwd.getpwnam(sudo_user).pw_dir)
        except (ImportError, KeyError):  # pragma: no cover - unknown user
            home = Path("/home") / sudo_user
        return home / ".config" / "btrfs-remote-backup" / _FILE_NAME
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg and Path(xdg).is_absolute() else Path.home() / ".config"
    return base / "btrfs-remote-backup" / _FILE_NAME


def _clean(values: dict[str, Any]) -> dict[str, Any]:
    """Keep only the remembered fields with usable, non-empty values."""
    cleaned: dict[str, Any] = {}
    for name in REMEMBERED_FIELDS:
        value = values.get(name)
        if value is None or value == "":
            continue
        if name == "port":
            try:
                port = int(value)
            except (TypeError, ValueError):
                continue
            if 0 < port < 65536:
                cleaned[name] = port
            continue
        cleaned[name] = str(value)
    return cleaned


def load_last_setup(path: Path | None = None) -> dict[str, Any]:
    """The values of the last remote setup run, or ``{}``."""
    path = path or memory_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        log.debug("ignoring remembered setup values in %s: %s", path, exc)
        return {}
    return _clean(data) if isinstance(data, dict) else {}


def save_last_setup(values: dict[str, Any], path: Path | None = None) -> None:
    """Remember the values of this run (secrets are never written)."""
    path = path or memory_path()
    data = load_last_setup(path)
    data.update(_clean(values))
    ids = _sudo_ids()
    try:
        missing = [parent for parent in path.parents if not parent.exists()]
        path.parent.mkdir(parents=True, exist_ok=True)
        if ids:
            # Directories root creates in the user's home belong to the user.
            for directory in missing:
                os.chown(directory, *ids)
        fd, tmp = tempfile.mkstemp(prefix=".last-remote-setup-", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2, sort_keys=True)
                handle.write("\n")
            os.chmod(tmp, 0o600)
            if ids:
                os.chown(tmp, *ids)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    except OSError as exc:
        log.warning("could not remember the setup values in %s: %s", path, exc)
