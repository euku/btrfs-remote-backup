"""Core onboarding and setup logic for btrfs-remote-backup.

Provides subvolume auto-detection, retention presets, SSH key provisioning,
remote setup helpers, destination testing, and TOML configuration writing.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path

from ..config import Config, Destination, destination_path_key, parse_config
from ..errors import BtrfsRemoteBackupError
from ..i18n import Translatable
from ..journal import audited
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

#: Standard private-key names searched under ``~/.ssh`` (newest first).
SSH_KEY_NAMES = ("id_ed25519", "id_ecdsa", "id_rsa", "id_dsa")

#: Where a remote SSH destination is stored by default.
DEFAULT_DEST_PATH = "/mnt/backup-disk/btrfs-remote-backup"


def ssh_identity_dirs() -> list[Path]:
    """``.ssh`` directories that may hold the current user's private keys.

    Under ``sudo`` the interactive user is ``SUDO_USER``; their ``~/.ssh`` is
    searched FIRST so setup suggests the key people actually use.
    """
    dirs: list[Path] = []
    sudo_user = os.environ.get("SUDO_USER")
    if sudo_user:
        try:
            import pwd

            sudo_home = Path(pwd.getpwnam(sudo_user).pw_dir)
        except (ImportError, KeyError):  # pragma: no cover - non-POSIX or unknown user
            sudo_home = Path("/home") / sudo_user
        candidate = sudo_home / ".ssh"
        if candidate not in dirs:
            dirs.append(candidate)
    home_ssh = Path.home() / ".ssh"
    if home_ssh not in dirs:
        dirs.append(home_ssh)
    return dirs


def guess_private_key() -> Path:
    """Guess the current user's private SSH key under ``~/.ssh/id_*``.

    The first existing standard identity wins so setup prompts can show a
    value taken from the system; without one the conventional
    ``~/.ssh/id_ed25519`` path is suggested.
    """
    for directory in ssh_identity_dirs():
        for name in SSH_KEY_NAMES:
            candidate = directory / name
            if candidate.is_file():
                return candidate
    fallback_home = ssh_identity_dirs()[0].parent
    return fallback_home / ".ssh" / "id_ed25519"


def guess_admin_user() -> str:
    """Account name suggested for the administrator SSH target."""
    try:
        import getpass

        user = os.environ.get("SUDO_USER") or getpass.getuser()
    except (ImportError, OSError, KeyError):  # pragma: no cover - exotic environments
        user = os.environ.get("SUDO_USER") or ""
    return user or "admin"


def guess_admin_target(host: str = "") -> str:
    """Suggested ``user@host`` administrator target for remote provisioning."""
    return f"{guess_admin_user()}@{host}" if host else f"{guess_admin_user()}@<host>"


def _example_config_candidates() -> tuple[Path, ...]:
    """Locations used by source checkouts and installed packages."""

    return (
        Path(__file__).resolve().parents[3] / "data/config/config.example.toml",
        Path(sys.prefix) / "share/btrfs-remote-backup/config.example.toml",
        Path("/usr/share/btrfs-remote-backup/config.example.toml"),
        # Older versions installed it as documentation, which minimal
        # Debian installations drop (dpkg path-exclude=/usr/share/doc/*).
        Path(sys.prefix) / "share/doc/btrfs-remote-backup/config.example.toml",
        Path("/usr/share/doc/btrfs-remote-backup/config.example.toml"),
    )


def ensure_config_file(path: Path) -> bool:
    """Create the initial config from the packaged example if absent.

    Returns ``True`` when a new file was created. Existing files are never
    replaced; setup later writes the reviewed configuration atomically.
    """

    if path.exists():
        return False
    source = next(
        (candidate for candidate in _example_config_candidates() if candidate.is_file()),
        None,
    )
    if source is None:
        raise BtrfsRemoteBackupError(
            Translatable(
                "cannot create the initial configuration: config.example.toml was not installed"
            )
        )
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.initial.tmp")
        shutil.copyfile(source, temporary)
        os.chmod(temporary, 0o640)
        os.replace(temporary, path)
    except OSError as exc:
        try:
            temporary.unlink()
        except (UnboundLocalError, FileNotFoundError):
            pass
        raise BtrfsRemoteBackupError(
            Translatable("cannot create {path}: {error}", path=path, error=exc)
        ) from exc
    return True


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

    # Detect callouts / warnings, scoped to the detected subvolumes.
    warnings: list[str] = []
    for source in sources:
        for warning in check_subvolume_warnings(Path(str(source["subvolume"]))):
            if warning not in warnings:
                warnings.append(warning)

    return sources, warnings


def check_subvolume_warnings(
    subvolume: Path, swaps_path: Path = Path("/proc/swaps")
) -> list[str]:
    """Run the setup warning checks against one subvolume.

    These are the same callouts the CLI ``setup`` wizard prints, but scoped to
    the given subvolume so they make sense for any source path: Docker/libvirt
    storage that would inflate every snapshot, and active swapfiles that need
    special NOCOW handling on Btrfs.
    """
    if not subvolume.exists():
        return [Translatable("Path does not exist: {path}", path=subvolume)]

    warnings: list[str] = []
    if (subvolume / "var/lib/docker").exists():
        warnings.append(
            Translatable(
                "/var/lib/docker detected. Consider excluding Docker storage to save space."
            )
        )
    if (subvolume / "var/lib/libvirt").exists():
        warnings.append(
            Translatable(
                "/var/lib/libvirt detected. VM disk images may cause large incremental "
                "snapshots."
            )
        )
    for swapfile in active_swapfiles(swaps_path):
        try:
            inside = swapfile.is_relative_to(subvolume)
        except ValueError:  # pragma: no cover - different drives on Windows
            inside = False
        if inside:
            warnings.append(
                Translatable(
                    "Active swapfile detected on this subvolume ({path}). "
                    "Swapfiles on Btrfs subvolumes require special NOCOW setup.",
                    path=swapfile,
                )
            )
            break
    return warnings


def active_swapfiles(swaps_path: Path = Path("/proc/swaps")) -> list[Path]:
    """Currently active swap *files* (partitions are ignored)."""
    if not swaps_path.exists():
        return []
    try:
        lines = swaps_path.read_text().splitlines()[1:]
    except OSError:  # pragma: no cover
        return []
    swapfiles: list[Path] = []
    for line in lines:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "file":
            swapfiles.append(Path(parts[0]))
    return swapfiles


def _check_is_btrfs(path: Path, runner: Runner) -> bool:
    res = runner.run(["stat", "-f", "-c", "%T", str(path)], check=False)
    return res.ok and "btrfs" in res.stdout.lower()


def generate_ssh_key(
    key_path: Path = Path("/var/lib/btrfs-remote-backup/ssh/id_ed25519"),
    runner: Runner | None = None,
) -> tuple[Path, str]:
    """Generate an ED25519 SSH keypair if it doesn't already exist.

    Returns:
        (key_path, public_key_text)
    """
    runner = runner or Runner()
    pub_path = Path(f"{key_path}.pub")

    if not key_path.exists():
        with audited("generate-ssh-key", path=key_path):
            _create_ssh_key(key_path, runner)

    if not pub_path.exists():
        raise BtrfsRemoteBackupError(Translatable("public key missing at {path}", path=pub_path))
    try:
        # chmod only when the mode is wrong: a root-owned key from an earlier
        # elevated run must stay usable without forcing a re-authentication.
        if key_path.exists():
            _secure_mode(key_path, 0o600)
        _secure_mode(pub_path, 0o644)
    except OSError as exc:
        raise BtrfsRemoteBackupError(
            Translatable("could not secure SSH key permissions: {error}", error=exc)
        ) from exc

    return key_path, pub_path.read_text().strip()


def _create_ssh_key(key_path: Path, runner: Runner) -> None:
    try:
        key_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise BtrfsRemoteBackupError(
            Translatable("cannot create {path}: {error}", path=key_path.parent, error=exc)
        ) from exc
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
        detail = (res.stderr or res.stdout or "").strip()
        raise BtrfsRemoteBackupError(
            Translatable("failed to generate SSH key: {detail}", detail=detail)
        )


def _secure_mode(path: Path, mode: int) -> None:
    if stat.S_IMODE(path.stat().st_mode) != mode:
        path.chmod(mode)


def get_remote_setup_one_liner(
    pub_key: str,
    remote_path: str = "",
    helper_path: str = "/usr/local/libexec/btrfs-remote-backup-receiver",
) -> str:
    """Generate the canonical forced-key directive.

    ``remote_path`` is intentionally unused: the destination root belongs in a
    root-owned receiver configuration file, never in an authorized-key command
    or an environment assignment.  Keep the parameter for callers of the old
    wizard presenter while the UI migrates.
    """
    del remote_path
    options = (
        f'command="/usr/bin/sudo -n {helper_path} --stdio",'
        "no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty,no-user-rc"
    )
    return f"{options} {pub_key}"


def test_destination_connection(
    destination: Destination, runner: Runner | None = None
) -> tuple[list[str], str]:
    """Validate the destination configuration and its reachability.

    Returns ``(warnings, command_line)`` where ``command_line`` is the shell
    command equivalent to the check, so the user can verify the connection
    externally.  Raises on any configuration or reachability problem.
    """
    runner = runner or Runner()
    dest = make_destination(destination, runner)
    warnings = dest.check_reachable()
    return warnings, dest.test_command_line()


def config_to_dict(config: Config) -> dict[str, object]:
    """The Config as a plain mapping in :func:`render_config_toml`'s shape.

    Lets callers rewrite one section (for example the destination after a
    remote setup) without losing the rest of the configuration.
    """
    return {
        "version": config.version,
        "language": config.language,
        "schedule": {
            "mode": config.schedule.mode,
            "custom": config.schedule.custom,
            "on_ac_only": config.schedule.on_ac_only,
            "require_network": config.schedule.require_network,
            "skip_if_metered": config.schedule.skip_if_metered,
        },
        "sources": [
            {
                "subvolume": str(source.subvolume),
                "name": source.name,
                "enabled": source.enabled,
                "exclude": list(source.exclude),
            }
            for source in config.sources
        ],
        "destination": {
            "type": config.destination.type,
            "path": str(config.destination.path),
            "other_path": (
                str(config.destination.other_path) if config.destination.other_path else None
            ),
            "host": config.destination.host,
            "port": config.destination.port,
            "user": config.destination.user,
            "key": str(config.destination.key) if config.destination.key else None,
            "known_hosts": (
                str(config.destination.known_hosts)
                if config.destination.known_hosts
                else None
            ),
            "bandwidth_limit_kbps": config.destination.bandwidth_limit_kbps,
            "compression": config.destination.compression,
        },
        "retention": {
            "keep_all_hours": config.retention.keep_all_hours,
            "keep_hourly": config.retention.keep_hourly,
            "keep_daily": config.retention.keep_daily,
            "keep_weekly": config.retention.keep_weekly,
            "keep_monthly": config.retention.keep_monthly,
            "keep_yearly": config.retention.keep_yearly,
        },
        "local_retention": {"keep_snapshots": config.local_retention.keep_snapshots},
        "behaviour": {
            "allow_full_send": config.behaviour.allow_full_send,
            "notify": config.behaviour.notify,
        },
        "paths": {
            "snapshot_base": str(config.snapshot_base),
            "state": str(config.state_path),
            "lock": str(config.lock_path),
        },
    }



def changed_settings(before: Config | None, after: Config) -> list[str]:
    """Dotted names of the settings that differ, e.g. ``retention.keep_daily``.

    Used to describe a saved configuration in the audit log without copying
    the whole file into it.  Lists (the sources) are compared as one value.
    """
    if before is None:
        return ["(all)"]
    changed: list[str] = []

    def walk(prefix: str, old: object, new: object) -> None:
        if isinstance(old, dict) and isinstance(new, dict):
            for key in sorted(set(old) | set(new)):
                walk(f"{prefix}.{key}" if prefix else key, old.get(key), new.get(key))
        elif old != new:
            changed.append(prefix)

    walk("", config_to_dict(before), config_to_dict(after))
    return changed

def _toml_string(value: object) -> str:
    """Quote a TOML basic string without allowing data to alter the syntax."""

    return json.dumps(str(value), ensure_ascii=False)


def render_config_toml(data: dict[str, object]) -> str:
    """Render a dict structured as Config into valid TOML string."""
    lines: list[str] = [
        "# /etc/btrfs-remote-backup/config.toml",
        f"version = {data.get('version', 2)}",
        f"language = {_toml_string(data.get('language') or 'auto')}",
        "",
    ]

    # [schedule]
    sched = data.get("schedule", {})
    if isinstance(sched, dict):
        lines.append("[schedule]")
        lines.append(f"mode = {_toml_string(sched.get('mode', 'hourly'))}")
        if sched.get("custom"):
            lines.append(f"custom = {_toml_string(sched.get('custom'))}")
        lines.append(f'on_ac_only = {str(sched.get("on_ac_only", True)).lower()}')
        lines.append(f"require_network = {_toml_string(sched.get('require_network', 'any'))}")
        lines.append(f'skip_if_metered = {str(sched.get("skip_if_metered", True)).lower()}')
        lines.append("")

    # [[source]]
    sources = data.get("sources", [])
    if isinstance(sources, list):
        for src in sources:
            if isinstance(src, dict):
                lines.append("[[source]]")
                lines.append(f"subvolume = {_toml_string(src.get('subvolume'))}")
                lines.append(f"name = {_toml_string(src.get('name'))}")
                lines.append(f'enabled = {str(src.get("enabled", True)).lower()}')
                excludes = src.get("exclude") or []
                if isinstance(excludes, (list, tuple)) and excludes:
                    rendered = ", ".join(_toml_string(pattern) for pattern in excludes)
                    lines.append(f"exclude = [{rendered}]")
                lines.append("")

    # [destination]
    dest = data.get("destination", {})
    if isinstance(dest, dict):
        lines.append("[destination]")
        dest_type = str(dest.get("type", "ssh"))
        other_type = "local" if dest_type == "ssh" else "ssh"
        lines.append(f"type = {_toml_string(dest_type)}")
        # ``path`` is the active type's path; ``other_path`` the inactive one.
        # Each is written under its own key (remote_path / local_path).
        paths = ((dest_type, dest.get("path")), (other_type, dest.get("other_path")))
        for key_type, value in paths:
            if value:
                lines.append(f"{destination_path_key(key_type)} = {_toml_string(value)}")
        if dest.get("host"):
            lines.append(f"host = {_toml_string(dest.get('host'))}")
        if dest.get("port") and dest.get("port") != 22:
            lines.append(f'port = {dest.get("port")}')
        if dest.get("user"):
            lines.append(f"user = {_toml_string(dest.get('user'))}")
        if dest.get("key"):
            lines.append(f"key = {_toml_string(dest.get('key'))}")
        if dest.get("known_hosts"):
            lines.append(f"known_hosts = {_toml_string(dest.get('known_hosts'))}")
        # ``helper`` was an old deployment selector.  It is deliberately not
        # written: the canonical receiver path is fixed by remote setup.
        if dest.get("bandwidth_limit_kbps"):
            lines.append(f'bandwidth_limit_kbps = {dest.get("bandwidth_limit_kbps")}')
        if dest.get("compression"):
            lines.append(f"compression = {_toml_string(dest.get('compression'))}")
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

    # [paths]
    paths = data.get("paths", {})
    if isinstance(paths, dict) and paths:
        lines.append("[paths]")
        if paths.get("snapshot_base"):
            lines.append(f"snapshot_base = {_toml_string(paths.get('snapshot_base'))}")
        if paths.get("state"):
            lines.append(f"state = {_toml_string(paths.get('state'))}")
        if paths.get("lock"):
            lines.append(f"lock = {_toml_string(paths.get('lock'))}")
        lines.append("")

    # [behaviour]
    beh = data.get("behaviour", {})
    if isinstance(beh, dict):
        lines.append("[behaviour]")
        lines.append(f"allow_full_send = {_toml_string(beh.get('allow_full_send', 'ask'))}")
        lines.append(f"notify = {_toml_string(beh.get('notify', 'errors'))}")
        lines.append("")

    return "\n".join(lines)


def parse_config_dict(data: dict[str, object]) -> Config:
    """Validate a :func:`render_config_toml`-shaped mapping as a Config.

    The mapping's ``destination.path`` is the active type's path, which the
    TOML schema stores under ``remote_path`` or ``local_path``.  Going through
    the renderer keeps that translation in one place and validates exactly
    what would be written.
    """
    import tomllib

    return parse_config(tomllib.loads(render_config_toml(data)))


def save_config_toml(
    data: dict[str, object],
    config_path: Path = Path("/etc/btrfs-remote-backup/config.toml"),
) -> Config:
    """Render data to TOML, write atomically, and return parsed Config object."""
    toml_str = render_config_toml(data)
    # Parse before replacing the live file: a bad generated policy can never
    # leave the daemon with a half-written or invalid configuration.
    import tomllib

    parsed_config = parse_config(tomllib.loads(toml_str))
    config_path.parent.mkdir(parents=True, exist_ok=True)
    old_mode = config_path.stat().st_mode & 0o777 if config_path.exists() else 0o640
    fd, temporary = tempfile.mkstemp(
        prefix=f".{config_path.name}.", suffix=".tmp", dir=config_path.parent
    )
    tmp_path = Path(temporary)
    try:
        os.fchmod(fd, old_mode)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(toml_str)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, config_path)
        try:
            directory_fd = os.open(config_path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            pass
    except Exception:
        try:
            tmp_path.unlink()
        except FileNotFoundError:
            pass
        raise

    return parsed_config
