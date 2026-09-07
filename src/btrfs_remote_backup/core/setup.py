"""Core onboarding and setup logic for btrfs-remote-backup.

Provides subvolume auto-detection, retention presets, SSH key provisioning,
remote setup helpers, destination testing, and TOML configuration writing.
"""

from __future__ import annotations

import os
from pathlib import Path

from ..config import Config, Destination, parse_config
from ..errors import BtrfsRemoteBackupError
from .remote import make_destination
from .runner import Runner

PRESETS = {
    "conservative": {
        "schedule": {"mode": "hourly"},
        "retention": {
            "keep_all_hours": 24,
            "keep_hourly": 48,
            "keep_daily": 30,
            "keep_weekly": 12,
            "keep_monthly": 12,
            "keep_yearly": 5,
        },
        "local_retention": {"keep_snapshots": 3},
    },
    "balanced": {
        "schedule": {"mode": "hourly"},
        "retention": {
            "keep_all_hours": 24,
            "keep_hourly": 48,
            "keep_daily": 14,
            "keep_weekly": 8,
            "keep_monthly": 12,
            "keep_yearly": 3,
        },
        "local_retention": {"keep_snapshots": 2},
    },
    "space-saving": {
        "schedule": {"mode": "daily"},
        "retention": {
            "keep_all_hours": 12,
            "keep_hourly": 24,
            "keep_daily": 7,
            "keep_weekly": 4,
            "keep_monthly": 6,
            "keep_yearly": 1,
        },
        "local_retention": {"keep_snapshots": 1},
    },
}


def detect_subvolumes(runner: Runner | None = None) -> tuple[list[dict[str, object]], list[str]]:
    """Auto-detect candidate Btrfs subvolumes and potential warning callouts.

    Returns:
        (detected_sources, warnings)
        Where detected_sources is a list of dicts:
            {"subvolume": Path(...), "name": str, "enabled": bool, "is_btrfs": bool}
    """
    runner = runner or Runner()
    sources: list[dict[str, object]] = []
    seen: set[Path] = set()

    # Try reading /proc/mounts first
    proc_mounts = Path("/proc/mounts")
    if proc_mounts.exists():
        try:
            for line in proc_mounts.read_text().splitlines():
                parts = line.split()
                if len(parts) >= 3:
                    target, fstype = Path(parts[1]), parts[2]
                    if fstype == "btrfs" and target not in seen:
                        seen.add(target)
                        enabled = target in (Path("/"), Path("/home"))
                        name = "root" if target == Path("/") else target.name
                        sources.append(
                            {
                                "subvolume": target,
                                "name": name,
                                "enabled": enabled,
                                "is_btrfs": True,
                            }
                        )
        except OSError:  # pragma: no cover
            pass

    # Default fallback candidates if /proc/mounts didn't find any or isn't accessible
    if not sources:
        for candidate in (Path("/"), Path("/home")):
            if candidate.exists():
                is_btrfs = _check_is_btrfs(candidate, runner)
                sources.append(
                    {
                        "subvolume": candidate,
                        "name": "root" if candidate == Path("/") else candidate.name,
                        "enabled": is_btrfs,
                        "is_btrfs": is_btrfs,
                    }
                )

    # Detect callouts / warnings
    warnings: list[str] = []
    if Path("/var/lib/docker").exists():
        warnings.append(
            "/var/lib/docker detected. Consider excluding Docker storage to save space."
        )
    if Path("/var/lib/libvirt").exists():
        warnings.append(
            "/var/lib/libvirt detected. VM disk images may cause large incremental snapshots."
        )
    if Path("/swapfile").exists() or _has_active_swapfile():
        warnings.append(
            "Active swapfile detected on root subvolume. "
            "Swapfiles on Btrfs subvolumes require special NOCOW setup."
        )

    return sources, warnings


def _check_is_btrfs(path: Path, runner: Runner) -> bool:
    res = runner.run(["stat", "-f", "-c", "%T", str(path)], check=False)
    return res.ok and "btrfs" in res.stdout.lower()


def _has_active_swapfile() -> bool:
    swaps = Path("/proc/swaps")
    if swaps.exists():
        try:
            lines = swaps.read_text().splitlines()
            return len(lines) > 1
        except OSError:  # pragma: no cover
            pass
    return False


def generate_ssh_key(
    key_path: Path = Path("/var/lib/btrfs-remote-backup/id_ed25519"),
    runner: Runner | None = None,
) -> tuple[Path, str]:
    """Generate an ED25519 SSH keypair if it doesn't already exist.

    Returns:
        (key_path, public_key_text)
    """
    runner = runner or Runner()
    pub_path = Path(f"{key_path}.pub")

    if not key_path.exists():
        key_path.parent.mkdir(parents=True, exist_ok=True)
        res = runner.run(
            [
                "ssh-keygen",
                "-t",
                "ed25519",
                "-N",
                "",
                "-f",
                str(key_path),
                "-C",
                "btrfs-remote-backup",
            ],
            check=False,
        )
        if not res.ok:
            raise BtrfsRemoteBackupError(f"failed to generate SSH key: {res.stderr}")

    if not pub_path.exists():
        raise BtrfsRemoteBackupError(f"public key missing at {pub_path}")

    return key_path, pub_path.read_text().strip()


def get_remote_setup_one_liner(
    pub_key: str,
    remote_path: str,
    helper_path: str = "/usr/local/sbin/btrfs-remote-backup-helper",
) -> str:
    """Generate authorized_keys directive for the backup destination user."""
    options = (
        f'command="{helper_path}",no-port-forwarding,no-agent-forwarding,'
        "no-X11-forwarding,no-pty"
    )
    return f"{options} {pub_key}"


def test_destination_connection(
    destination: Destination, runner: Runner | None = None
) -> None:
    """Validate destination reachability."""
    runner = runner or Runner()
    dest = make_destination(destination, runner)
    dest.check_reachable()


def render_config_toml(data: dict[str, object]) -> str:
    """Render a dict structured as Config into valid TOML string."""
    lines: list[str] = [
        "# /etc/btrfs-remote-backup/config.toml",
        f"version = {data.get('version', 1)}",
        "",
    ]

    # [schedule]
    sched = data.get("schedule", {})
    if isinstance(sched, dict):
        lines.append("[schedule]")
        lines.append(f'mode = "{sched.get("mode", "hourly")}"')
        if sched.get("custom"):
            lines.append(f'custom = "{sched.get("custom")}"')
        lines.append(f'on_ac_only = {str(sched.get("on_ac_only", True)).lower()}')
        lines.append(f'require_network = "{sched.get("require_network", "any")}"')
        lines.append(f'skip_if_metered = {str(sched.get("skip_if_metered", True)).lower()}')
        lines.append("")

    # [[source]]
    sources = data.get("sources", [])
    if isinstance(sources, list):
        for src in sources:
            if isinstance(src, dict):
                lines.append("[[source]]")
                lines.append(f'subvolume = "{src.get("subvolume")}"')
                lines.append(f'name = "{src.get("name")}"')
                lines.append(f'enabled = {str(src.get("enabled", True)).lower()}')
                lines.append("")

    # [destination]
    dest = data.get("destination", {})
    if isinstance(dest, dict):
        lines.append("[destination]")
        lines.append(f'type = "{dest.get("type", "ssh")}"')
        lines.append(f'path = "{dest.get("path", "/")}"')
        if dest.get("host"):
            lines.append(f'host = "{dest.get("host")}"')
        if dest.get("port") and dest.get("port") != 22:
            lines.append(f'port = {dest.get("port")}')
        if dest.get("user"):
            lines.append(f'user = "{dest.get("user")}"')
        if dest.get("key"):
            lines.append(f'key = "{dest.get("key")}"')
        if dest.get("helper"):
            lines.append(f'helper = "{dest.get("helper")}"')
        if dest.get("bandwidth_limit_kbps"):
            lines.append(f'bandwidth_limit_kbps = {dest.get("bandwidth_limit_kbps")}')
        if dest.get("compression"):
            lines.append(f'compression = "{dest.get("compression")}"')
        lines.append("")

    # [retention]
    ret = data.get("retention", {})
    if isinstance(ret, dict):
        lines.append("[retention.remote]")
        lines.append(f'keep_all_hours = {ret.get("keep_all_hours", 24)}')
        lines.append(f'keep_hourly = {ret.get("keep_hourly", 48)}')
        lines.append(f'keep_daily = {ret.get("keep_daily", 14)}')
        lines.append(f'keep_weekly = {ret.get("keep_weekly", 8)}')
        lines.append(f'keep_monthly = {ret.get("keep_monthly", 12)}')
        lines.append(f'keep_yearly = {ret.get("keep_yearly", 3)}')
        lines.append("")

    local_ret = data.get("local_retention", {})
    if isinstance(local_ret, dict):
        lines.append("[retention.local]")
        lines.append(f'keep_snapshots = {local_ret.get("keep_snapshots", 2)}')
        lines.append("")

    # [behaviour]
    beh = data.get("behaviour", {})
    if isinstance(beh, dict):
        lines.append("[behaviour]")
        lines.append(f'allow_full_send = "{beh.get("allow_full_send", "ask")}"')
        lines.append(f'notify = "{beh.get("notify", "errors")}"')
        lines.append("")

    return "\n".join(lines)


def save_config_toml(
    data: dict[str, object],
    config_path: Path = Path("/etc/btrfs-remote-backup/config.toml"),
) -> Config:
    """Render data to TOML, write atomically, and return parsed Config object."""
    toml_str = render_config_toml(data)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = config_path.with_suffix(".tmp")
    tmp_path.write_text(toml_str, encoding="utf-8")
    os.replace(tmp_path, config_path)

    # Validate that generated TOML parses cleanly into Config
    import tomllib

    parsed_dict = tomllib.loads(toml_str)
    return parse_config(parsed_dict)
