"""The S2 deployment: constants and helpers shared by its tests.

See conftest.py for how the receiver is provisioned.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from systemtest_lib import BtrfsFs, run

ADMIN = "brb-admin"
ADMIN_KEY = Path("/root/.ssh/brb-admin")
BACKUP_USER = "btrfs-backup"
RECEIVER = Path("/usr/local/libexec/btrfs-remote-backup-receiver")
RECEIVER_CONF = Path("/etc/btrfs-remote-backup/receiver.conf")
RETENTION = {
    "keep_all_hours": 1000, "keep_hourly": 0, "keep_daily": 0,
    "keep_weekly": 0, "keep_monthly": 0, "keep_yearly": 0,
}


@dataclass
class Deployment:
    fs: BtrfsFs
    root: Path
    key: Path
    known_hosts: Path
    port: int
    setup_messages: tuple[str, ...]

    def destination(self, **overrides) -> dict:
        values = {
            "type": "ssh",
            "host": "localhost",
            "port": self.port,
            "user": BACKUP_USER,
            "remote_path": str(self.root),
            "key": str(self.key),
            "known_hosts": str(self.known_hosts),
            "compression": "none",
        }
        values.update(overrides)
        return values


def create_admin() -> None:
    """An administrator with passwordless sudo, reachable with a key over SSH."""
    if run(["id", ADMIN], check=False).returncode != 0:
        run(["useradd", "--create-home", "--shell", "/bin/bash", "--groups", "sudo", ADMIN])
    sudoers = Path(f"/etc/sudoers.d/{ADMIN}")
    sudoers.write_text(f"{ADMIN} ALL=(ALL) NOPASSWD: ALL\n")
    sudoers.chmod(0o440)
    run(["visudo", "-cf", sudoers])
    ADMIN_KEY.parent.mkdir(mode=0o700, exist_ok=True)
    if not ADMIN_KEY.exists():
        run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", ADMIN_KEY])
    ssh_dir = Path(f"/home/{ADMIN}/.ssh")
    ssh_dir.mkdir(mode=0o700, exist_ok=True)
    (ssh_dir / "authorized_keys").write_text(Path(f"{ADMIN_KEY}.pub").read_text())
    run(["chown", "-R", f"{ADMIN}:{ADMIN}", ssh_dir])
    (ssh_dir / "authorized_keys").chmod(0o600)
    # The administrator's own client trusts the host, as an operator's would.
    known = Path("/root/.ssh/known_hosts")
    scan = run(["ssh-keyscan", "-p", "22", "localhost"]).stdout
    existing = known.read_text() if known.exists() else ""
    known.write_text(existing + scan)



def ssh_receiver(
    deployment: Deployment,
    payload: bytes,
    *extra_ssh: str,
    command: list[str] | None = None,
    timeout: float = 120,
):
    """Talk to the forced receiver with the backup key, as the client does."""
    argv = [
        "ssh", "-T", "-p", str(deployment.port),
        "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
        "-o", "StrictHostKeyChecking=yes",
        "-o", f"UserKnownHostsFile={deployment.known_hosts}",
        "-i", str(deployment.key),
        *extra_ssh,
        f"{BACKUP_USER}@localhost",
        *(command or []),
    ]
    return run(argv, input=payload, check=False, text=False, timeout=timeout)
