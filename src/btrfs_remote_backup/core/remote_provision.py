"""One-shot administrator provisioning for an SSH destination.

Normal backup traffic never uses this module.  It is deliberately kept apart
from the protocol client because the administrator upload is an installation
operation, not a remote backup command.
"""

from __future__ import annotations

import base64
import hashlib
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..config import Destination
from ..errors import BtrfsRemoteBackupError, ConfigError


def _asset(name: str) -> Path:
    candidates = (
        Path(__file__).resolve().parents[3] / "remote" / name,
        Path(sys.prefix) / "share/btrfs-remote-backup" / name,
        Path("/usr/share/btrfs-remote-backup") / name,
        Path("/usr/lib/btrfs-remote-backup") / name,
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise ConfigError(f"cannot find remote setup asset {name}")


def provision_remote(
    *,
    admin: str,
    destination: Destination,
    public_key: Path,
    retention: dict[str, int],
    ssh_key: Path | None = None,
    setup_script: Path | None = None,
    receiver_script: Path | None = None,
    echo: Callable[[str], None] | None = None,
) -> None:
    """Install the fixed receiver using one temporary admin SSH session.

    The remote setup script is uploaded rather than fetched from the network.
    Remote shell text is constructed only with ``shlex.join`` from fixed command
    words and generated paths.  Backup operations subsequently use the forced
    receiver key and never call this function.

    With ``echo`` the remote installer output is captured and forwarded line
    by line (used by the GUI); without it the session streams to the terminal.
    """

    if destination.type != "ssh":
        raise ConfigError("remote provisioning requires an SSH destination")
    if not public_key.is_file():
        raise ConfigError(f"public key does not exist: {public_key}")
    if not admin or any(char.isspace() for char in admin):
        raise ConfigError("admin must be a user@host SSH target")
    required = (
        "keep_all_hours",
        "keep_hourly",
        "keep_daily",
        "keep_weekly",
        "keep_monthly",
        "keep_yearly",
    )
    if any(key not in retention for key in required):
        raise ConfigError("remote provisioning requires a complete retention policy")

    setup_script = setup_script or _asset("setup-remote.sh")
    receiver_script = receiver_script or _asset("btrfs-remote-backup-helper")
    if not setup_script.is_file() or not receiver_script.is_file():
        raise ConfigError("remote setup assets are missing")

    ssh = ["ssh", "-T", "-p", str(destination.port), "-o", "BatchMode=yes"]
    scp = ["scp", "-P", str(destination.port)]
    if ssh_key:
        ssh += ["-i", str(ssh_key), "-o", "IdentitiesOnly=yes"]
        scp += ["-i", str(ssh_key), "-o", "IdentitiesOnly=yes"]
    ssh += [admin]

    def run(argv: list[str], *, check: bool = True) -> None:
        # Output is always captured so a failure can quote the tool's own
        # diagnostics (e.g. "ssh: Could not resolve hostname ...") instead of
        # a bare exit status, then forwarded line by line.
        result = subprocess.run(argv, check=False, text=True, capture_output=True)
        out_lines = (result.stdout or "").splitlines()
        err_lines = (result.stderr or "").splitlines()
        if echo is not None:
            for line in out_lines:
                echo(line)
            for line in err_lines:
                echo(line)
        else:
            for line in out_lines:
                print(line)
            for line in err_lines:
                print(line, file=sys.stderr)
        if check and result.returncode != 0:
            detail = "\n".join(err_lines + out_lines).strip()
            raise BtrfsRemoteBackupError(
                f"remote setup command failed (exit {result.returncode}): "
                f"{shlex.join(argv)}\n{detail}"
            )

    with tempfile.TemporaryDirectory(prefix="brb-setup-") as local_tmp:
        local_pub = Path(local_tmp) / "receiver.pub"
        shutil.copyfile(public_key, local_pub)
        remote_dir = f"/tmp/btrfs-remote-backup-{os.getpid()}-{uuid.uuid4().hex}"
        remote_setup = f"{remote_dir}/setup-remote.sh"
        remote_receiver = f"{remote_dir}/btrfs-remote-backup-helper"
        remote_pub = f"{remote_dir}/receiver.pub"
        run(ssh + [shlex.join(["install", "-d", "-m", "700", remote_dir])])
        run(scp + [str(setup_script), f"{admin}:{remote_setup}"])
        run(scp + [str(receiver_script), f"{admin}:{remote_receiver}"])
        run(scp + [str(local_pub), f"{admin}:{remote_pub}"])
        setup_args = [
            "bash",
            remote_setup,
            "--path",
            str(destination.path),
            "--public-key-file",
            remote_pub,
            "--receiver-source",
            remote_receiver,
        ]
        for key in required:
            setup_args.extend([f"--{key.replace('_', '-')}", str(retention[key])])
        try:
            run(ssh + [shlex.join(setup_args)])
        finally:
            run(ssh + [shlex.join(["rm", "-rf", "--", remote_dir])], check=False)


@dataclass(frozen=True)
class RemoteSetupResult:
    """Outcome of one guided remote-setup run.

    ``destination`` holds the values that worked for provisioning and can be
    merged into the current configuration.  ``messages`` narrate the run and
    ``warnings`` collect non-fatal follow-ups (host-key pinning problems, a
    failing post-setup connection check).
    """

    destination: dict[str, object]
    messages: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


def destination_values(destination: Destination) -> dict[str, object]:
    """The destination fields a successful remote setup writes to the config."""
    return {
        "type": destination.type,
        "host": destination.host,
        "port": destination.port,
        "user": destination.user,
        "path": str(destination.path),
        "key": str(destination.key) if destination.key else None,
        "known_hosts": str(destination.known_hosts) if destination.known_hosts else None,
    }


def _host_key_fingerprint(scan_line: str) -> str:
    """Format the SHA256 fingerprint of one ``ssh-keyscan`` line."""
    parts = scan_line.split()
    if len(parts) < 3:
        return scan_line.strip()
    try:
        raw = base64.b64decode(parts[2] + "===")
        digest = hashlib.sha256(raw).digest()
        return "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")
    except Exception:  # noqa: BLE001 - fingerprint display must never fail
        return parts[1]


def pin_host_key(
    host: str,
    port: int,
    known_hosts: Path,
    write_file: Callable[[str, str], None] | None = None,
) -> tuple[list[str], str | None]:
    """Record the destination host key so strict checking passes later.

    ``ssh-keyscan`` answers over the network, so the fingerprint is returned
    for display next to the pinned entry.  Best effort: every failure becomes
    a warning instead of an exception, because provisioning already worked at
    this point.
    """
    try:
        result = subprocess.run(
            ["ssh-keyscan", "-p", str(port), host],
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [f"could not fetch the SSH host key for {host}: {exc}"], None
    lines = [
        line
        for line in (result.stdout or "").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    if result.returncode != 0 or not lines:
        detail = (result.stderr or "").strip()
        return [f"ssh-keyscan returned no host key for {host}: {detail or 'no output'}"], None
    fingerprint = _host_key_fingerprint(lines[0])
    path = Path(known_hosts)
    try:
        existing = path.read_text() if path.is_file() else ""
    except OSError as exc:
        return [f"could not read {path}: {exc}"], fingerprint
    new_lines = [line for line in lines if line not in existing]
    if not new_lines:
        return [], fingerprint
    separator = "" if not existing or existing.endswith("\n") else "\n"
    content = existing + separator + "\n".join(new_lines) + "\n"
    try:
        if write_file is not None:
            write_file(str(path), content)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
    except (OSError, ValueError, PermissionError) as exc:
        return [f"could not write {path}: {exc}"], fingerprint
    return [], fingerprint


def run_remote_setup(
    *,
    admin: str,
    admin_key: Path | None,
    destination: Destination,
    public_key: Path,
    retention: dict[str, int],
    provision: Callable[..., None] | None = None,
    verify: Callable[[Destination], object] | None = None,
    write_file: Callable[[str, str], None] | None = None,
    echo: Callable[[str], None] | None = None,
) -> RemoteSetupResult:
    """Provision the remote receiver and report the values that worked.

    This is the guided remote-setup step shared by ``btrfs-remote-backup
    setup`` and the settings window: one administrator session installs the
    canonical receiver, the destination host key is pinned, and a real
    end-to-end check validates the result.  When it returns normally,
    ``result.destination`` is safe to merge into the current configuration.
    """
    if destination.type != "ssh":
        raise ConfigError("remote setup requires an SSH destination")
    provision = provision or provision_remote
    provision(
        admin=admin,
        destination=destination,
        public_key=public_key,
        retention=retention,
        ssh_key=Path(admin_key).expanduser() if admin_key else None,
        echo=echo,
    )
    messages = ["Remote receiver installed and retention policy persisted."]
    warnings: list[str] = []
    if destination.known_hosts:
        pin_warnings, fingerprint = pin_host_key(
            str(destination.host),
            destination.port,
            destination.known_hosts,
            write_file=write_file,
        )
        if fingerprint:
            messages.append(
                f"Destination host key ({fingerprint}) pinned to {destination.known_hosts}."
            )
        warnings.extend(pin_warnings)
    if verify is None:
        from .setup import test_destination_connection as verify
    try:
        verify(destination)
        messages.append("Destination check after setup: OK")
    except Exception as exc:  # noqa: BLE001 - a check problem is reported, not fatal
        warnings.append(f"destination check after setup failed: {exc}")
    return RemoteSetupResult(
        destination=destination_values(destination),
        messages=tuple(messages),
        warnings=tuple(warnings),
    )
