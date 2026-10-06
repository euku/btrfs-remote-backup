"""One-shot administrator provisioning for an SSH destination.

Normal backup traffic never uses this module.  It is deliberately kept apart
from the protocol client because the administrator upload is an installation
operation, not a remote backup command.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

from ..config import Destination
from ..errors import ConfigError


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
) -> None:
    """Install the fixed receiver using one temporary admin SSH session.

    The remote setup script is uploaded rather than fetched from the network.
    Remote shell text is constructed only with ``shlex.join`` from fixed command
    words and generated paths.  Backup operations subsequently use the forced
    receiver key and never call this function.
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
        subprocess.run(argv, check=check, text=True)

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
