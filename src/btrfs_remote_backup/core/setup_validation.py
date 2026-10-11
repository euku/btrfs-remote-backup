"""Field checks for the remote setup, run while the values are typed.

Every function returns ``{field: message}`` for the fields that are wrong (an
empty dict means the values are usable).  The checks are local and cheap --
no DNS lookups or SSH connections -- so they can run on every keystroke; the
remote preflight in :mod:`.remote_provision` still verifies the rest.
"""

from __future__ import annotations

import ipaddress
import os
import re
import stat
from pathlib import Path, PurePosixPath

from ..config import DEFAULT_SSH_USER
from ..i18n import _

#: Hosts used as examples; a setup against them can never work.
PLACEHOLDER_HOSTS = frozenset({"backup.example.net", "backup.example.com", "backup.example"})

_HOST_LABEL = re.compile(r"^(?!-)[A-Za-z0-9-]{1,63}(?<!-)$")
_POSIX_USER = re.compile(r"^[a-z_][a-z0-9_.-]{0,31}$")


def host_problem(host: str) -> str | None:
    """Why ``host`` cannot be used as an SSH host name, or ``None``."""
    if not host:
        return _("The remote host must not be empty.")
    if any(char.isspace() for char in host):
        return _("The remote host must not contain spaces.")
    if "://" in host:
        return _("Enter only the host name, without a scheme such as ssh://.")
    if "@" in host:
        return _("Enter only the host name; the user names are asked separately.")
    if host.lower() in PLACEHOLDER_HOSTS:
        return _("{host} is only an example; enter the real backup host.").format(host=host)
    candidate = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        address = None
    if address is not None:
        if address.version == 6:
            # ssh keeps the brackets as part of the name and the scp upload
            # ("user@host:path") cannot separate a bare IPv6 address.
            return _("IPv6 addresses are not supported here; enter a host name.")
        return None
    if ":" in host or "/" in host:
        return _("Enter only the host name; set the port in the SSH Port field.")
    name = host[:-1] if host.endswith(".") else host
    if len(name) > 253 or not all(_HOST_LABEL.match(label) for label in name.split(".")):
        return _("Not a valid host name: {host}").format(host=host)
    return None


def remote_path_problem(path: str) -> str | None:
    """Why ``path`` cannot be the remote destination path, or ``None``."""
    if not path:
        return _("The destination path must not be empty.")
    if any(char in path for char in "\n\r\0"):
        return _("The destination path must not contain line breaks.")
    if not path.startswith("/"):
        return _("The destination path must be absolute (start with /).")
    parts = PurePosixPath(path).parts
    if ".." in parts:
        return _("The destination path must not contain '..'.")
    if len(parts) < 2:
        return _("The destination path must not be the root directory.")
    return None


def account_problem(name: str, label: str) -> str | None:
    """Why ``name`` is not a usable POSIX account name, or ``None``."""
    if not name:
        return _("The {label} must not be empty.").format(label=label)
    if "@" in name:
        return _("Enter only the {label}; the host was already asked for.").format(label=label)
    if any(char.isspace() for char in name):
        return _("The {label} must not contain spaces.").format(label=label)
    if not _POSIX_USER.match(name):
        return _("Not a valid {label}: {name}").format(label=label, name=name)
    return None


def validate_destination(values: dict[str, str]) -> dict[str, str]:
    """Checks for the destination page (host, backup user, path)."""
    problems: dict[str, str] = {}
    host = host_problem(values.get("host", ""))
    if host:
        problems["host"] = host
    user = values.get("user", "")
    user_problem = account_problem(user, _("backup user"))
    if not user_problem and user != DEFAULT_SSH_USER:
        # remote/setup-remote.sh always creates this one account.
        user_problem = _(
            "The remote setup always creates the account {user}; "
            "other backup user names are not supported."
        ).format(user=repr(DEFAULT_SSH_USER))
    if user_problem:
        problems["user"] = user_problem
    path = remote_path_problem(values.get("path", ""))
    if path:
        problems["path"] = path
    return problems


def _local(text: str) -> Path:
    return Path(text).expanduser()


def _exists(path: Path) -> bool:
    # os.path never raises: an unreadable root-owned directory is "missing".
    return os.path.exists(path)


def _nearest_existing(path: Path) -> Path:
    for candidate in (path, *path.parents):
        if _exists(candidate):
            return candidate
    return Path("/")  # pragma: no cover - "/" always exists


def admin_key_problem(text: str) -> str | None:
    """Why ``text`` is not a usable administrator private key, or ``None``."""
    if not text:
        return _("The key file must not be empty.")
    path = _local(text)
    if not path.is_absolute():
        return _("The key file must be an absolute path.")
    if not _exists(path):
        return _("Local path does not exist: {path}").format(path=path)
    if not os.path.isfile(path):
        return _("The key file is not a file: {path}").format(path=path)
    if path.suffix == ".pub":
        return _("Select the private key, not the .pub public key.")
    if not os.access(path, os.R_OK):
        return _("The key file is not readable: {path}").format(path=path)
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        return _(
            "The key file is readable by group/others and ssh would refuse it; "
            "run: chmod 600 {path}"
        ).format(path=path)
    return None


def runtime_key_problem(text: str) -> str | None:
    """Why ``text`` cannot hold the runtime SSH key, or ``None``.

    A missing key is generated by the wizard, including missing parent
    directories, so only the nearest existing ancestor must be a directory.
    """
    if not text:
        return _("The runtime SSH key must not be empty.")
    path = _local(text)
    if not path.is_absolute():
        return _("The runtime SSH key must be an absolute path.")
    if path.suffix == ".pub":
        return _("Enter the private key path, not the .pub public key.")
    if _exists(path):
        if not os.path.isfile(path):
            return _("The runtime SSH key is not a file: {path}").format(path=path)
        if not os.path.isfile(f"{path}.pub"):
            return _("The public key is missing next to the runtime SSH key: {path}").format(
                path=f"{path}.pub"
            )
        return None
    ancestor = _nearest_existing(path.parent)
    if not os.path.isdir(ancestor):
        return _("Cannot create the runtime SSH key below {path}: not a directory.").format(
            path=ancestor
        )
    return None


def validate_access(values: dict[str, str]) -> dict[str, str]:
    """Checks for the administrator page (admin user, admin key, runtime key)."""
    problems: dict[str, str] = {}
    admin = account_problem(values.get("admin_user", ""), _("user name"))
    if admin:
        problems["admin_user"] = admin
    admin_key = admin_key_problem(values.get("admin_key", ""))
    if admin_key:
        problems["admin_key"] = admin_key
    key = runtime_key_problem(values.get("key", ""))
    if key:
        problems["key"] = key
    if "admin_key" not in problems and "key" not in problems:
        admin_path = _local(values["admin_key"])
        key_path = _local(values["key"])
        try:
            same = _exists(key_path) and os.path.samefile(admin_path, key_path)
        except OSError:
            same = False
        if same:
            problems["key"] = _(
                "The runtime SSH key must not be your administrator key; "
                "it gets restricted to backups on the destination."
            )
    return problems
