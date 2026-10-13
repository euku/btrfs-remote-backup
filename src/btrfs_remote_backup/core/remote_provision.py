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
import stat
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..config import Destination
from ..errors import BtrfsRemoteBackupError, ConfigError
from ..i18n import Translatable, join_translatable, localized
from ..journal import audited

#: Seconds ssh/scp wait for the destination to answer before giving up.
CONNECT_TIMEOUT = 15

#: Phrases that make a diagnostic line the likely root cause of a failure.
_CAUSE_MARKERS = (
    "error",
    "denied",
    "fail",
    "cannot",
    "could not",
    "not found",
    "no such",
    "not allowed",
    "required",
    "invalid",
    "refused",
    "timed out",
)


def _root_cause(*texts: str) -> str:
    """The one line of remote output that explains a failure."""
    lines = [
        line.strip()
        for text in texts
        for line in (text or "").splitlines()
        if line.strip()
    ]
    for line in lines:
        lowered = line.lower()
        if any(marker in lowered for marker in _CAUSE_MARKERS):
            return line
    return lines[0] if lines else "no output"


def _remote_error(
    summary: str,
    argv: list[str],
    result: subprocess.CompletedProcess[str],
    hints: tuple[str, ...] = (),
) -> BtrfsRemoteBackupError:
    """Build a failure message that leads with the highlighted root cause.

    The message is English in logs and the audit trail and translated where it
    is shown (see :class:`Translatable`); the tool output stays as it is.
    """
    stdout = result.stdout or ""
    stderr = result.stderr or ""
    lines: list[object] = [
        Translatable("ROOT CAUSE: {cause}", cause=_root_cause(stderr, stdout)),
        Translatable(
            "{summary} (exit {code}): {command}",
            summary=summary,
            code=result.returncode,
            command=shlex.join(argv),
        ),
    ]
    output = "\n".join(part for part in (stderr.strip(), stdout.strip()) if part)
    if output:
        lines.append(Translatable("output:"))
        lines.extend(f"  {line}" for line in output.splitlines())
    if hints:
        lines.append(Translatable("hints:"))
        lines.extend(Translatable("  - {hint}", hint=hint) for hint in hints)
    return BtrfsRemoteBackupError(join_translatable(lines))


def _check_script(check: str, error: str) -> str:
    """One remote probe that prints ``error: ...`` itself when it fails."""
    return f"{check} || {{ echo {shlex.quote('error: ' + error)} >&2; exit 1; }}"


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
    raise ConfigError(Translatable("cannot find remote setup asset {name}", name=name))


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

    With ``echo`` the remote installer output is forwarded line by line (used
    by the GUI); without it it is printed to the terminal.  Simple remote
    preflight checks (connection, root access, tools, destination path) run
    first and failures lead with the highlighted root cause.  Backup
    operations subsequently use the forced receiver key and never call this
    function.
    """

    if destination.type != "ssh":
        raise ConfigError(Translatable("remote provisioning requires an SSH destination"))
    if not public_key.is_file():
        raise ConfigError(Translatable("public key does not exist: {path}", path=public_key))
    if not admin or any(char.isspace() for char in admin):
        raise ConfigError(Translatable("admin must be a user@host SSH target"))
    required = (
        "keep_all_hours",
        "keep_hourly",
        "keep_daily",
        "keep_weekly",
        "keep_monthly",
        "keep_yearly",
    )
    if any(key not in retention for key in required):
        raise ConfigError(
            Translatable("remote provisioning requires a complete retention policy")
        )

    setup_script = setup_script or _asset("setup-remote.sh")
    receiver_script = receiver_script or _asset("btrfs-remote-backup-helper")
    uninstall_script = setup_script.with_name("uninstall-remote.sh")
    if not setup_script.is_file() or not receiver_script.is_file():
        raise ConfigError(Translatable("remote setup assets are missing"))
    if ssh_key is not None and not ssh_key.is_file():
        raise ConfigError(
            Translatable("administrator key file does not exist: {path}", path=ssh_key)
        )
    if ssh_key is not None and stat.S_IMODE(ssh_key.stat().st_mode) & 0o077:
        raise ConfigError(
            Translatable(
                "administrator key file {path} is readable by group/others; "
                "ssh refuses such keys -- run: chmod 600 {path}",
                path=ssh_key,
            )
        )

    # A connect timeout makes an unreachable host fail within seconds instead
    # of waiting for the TCP timeout (minutes) without any feedback.
    timeout = ["-o", f"ConnectTimeout={CONNECT_TIMEOUT}"]
    ssh = ["ssh", "-T", "-p", str(destination.port), "-o", "BatchMode=yes", *timeout]
    scp = ["scp", "-P", str(destination.port), "-o", "BatchMode=yes", *timeout]
    if ssh_key:
        ssh += ["-i", str(ssh_key), "-o", "IdentitiesOnly=yes"]
        scp += ["-i", str(ssh_key), "-o", "IdentitiesOnly=yes"]
    ssh += [admin]

    def announce(message: Translatable) -> None:
        # ``echo`` may be a logger (English) or a GUI log (calls localized()).
        if echo is not None:
            echo(message)
        else:
            print(localized(message))

    def run(
        argv: list[str], *, check: bool = True, forward: bool = True
    ) -> subprocess.CompletedProcess[str]:
        # Output is always captured so a failure can quote the tool's own
        # diagnostics (e.g. "ssh: Could not resolve hostname ...") instead of
        # a bare exit status, then forwarded line by line.
        result = subprocess.run(argv, check=False, text=True, capture_output=True)
        out_lines = (result.stdout or "").splitlines()
        err_lines = (result.stderr or "").splitlines()
        if forward:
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
            raise _remote_error(Translatable("remote setup command failed"), argv, result)
        return result

    def preflight(
        argv: list[str],
        ok_message: str,
        summary: str,
        hints: tuple[str, ...] = (),
    ) -> subprocess.CompletedProcess[str]:
        """Run one simple remote check and fail early with the root cause."""
        result = run(argv, check=False, forward=False)
        if result.returncode != 0:
            raise _remote_error(
                Translatable("remote setup preflight failed: {summary}", summary=summary),
                argv,
                result,
                hints,
            )
        announce(Translatable("Preflight: {message}", message=ok_message))
        return result

    key_hint = (
        Translatable(
            "check that the administrator key is the correct private key for "
            "{admin} (tried {key})",
            admin=admin,
            key=ssh_key,
        )
        if ssh_key
        else Translatable(
            "check that the administrator key is the correct private key for {admin}",
            admin=admin,
        )
    )
    connection_hints = (
        key_hint,
        Translatable(
            "if the key is protected by a passphrase, load it with ssh-add before the setup"
        ),
        Translatable(
            "verify the public key is listed in ~/.ssh/authorized_keys on the destination"
        ),
    )
    announce(
        Translatable(
            "Preflight: connecting to {admin} (port {port}) …",
            admin=admin,
            port=destination.port,
        )
    )
    preflight(
        ssh + ["true"],
        Translatable("administrator SSH connection OK ({admin})", admin=admin),
        Translatable("cannot connect to {admin}", admin=admin),
        hints=connection_hints,
    )
    uid = (
        preflight(
            ssh + ["id -u"],
            Translatable("checked the remote account"),
            Translatable("cannot query the remote account"),
        ).stdout
        or ""
    ).strip()
    remote_root = uid == "0"
    if not remote_root:
        preflight(
            ssh + ["sudo -n true"],
            Translatable("root access via passwordless sudo OK"),
            Translatable("cannot run commands as root on the destination"),
            hints=(
                Translatable(
                    "allow passwordless sudo for the administrator account "
                    "(e.g. a NOPASSWD rule in /etc/sudoers.d on the destination), "
                    "or use the root account as the administrator"
                ),
            ),
        )
    preflight(
        ssh + [
            _check_script(
                "command -v btrfs >/dev/null 2>&1",
                "btrfs-progs is required on the destination",
            )
        ],
        Translatable("btrfs-progs is available on the destination"),
        Translatable("btrfs-progs is required on the destination"),
    )
    preflight(
        ssh + [
            _check_script(
                "command -v realpath >/dev/null 2>&1",
                "realpath is required on the destination",
            )
        ],
        Translatable("realpath is available on the destination"),
        Translatable("realpath is required on the destination"),
    )
    parent = destination.path.parent
    quoted_parent = shlex.quote(str(parent))
    preflight(
        ssh + [
            _check_script(
                f"test -d {quoted_parent}",
                f"remote destination parent does not exist: {parent}",
            )
        ],
        Translatable("remote destination parent exists: {path}", path=parent),
        Translatable("remote destination parent does not exist: {path}", path=parent),
        hints=(
            Translatable(
                "create or mount the backup disk at {path} on the destination first",
                path=parent,
            ),
        ),
    )
    preflight(
        ssh + [
            _check_script(
                f"btrfs filesystem usage -- {quoted_parent} >/dev/null 2>&1",
                f"the destination path is not on a usable Btrfs filesystem: {parent}",
            )
        ],
        Translatable("remote destination is on Btrfs: {path}", path=parent),
        Translatable(
            "the destination path is not on a usable Btrfs filesystem: {path}", path=parent
        ),
        hints=(
            Translatable(
                "mount a Btrfs filesystem at {path} -- btrfs-remote-backup "
                "stores snapshots as Btrfs subvolumes",
                path=parent,
            ),
        ),
    )

    with tempfile.TemporaryDirectory(prefix="brb-setup-") as local_tmp:
        local_pub = Path(local_tmp) / "receiver.pub"
        shutil.copyfile(public_key, local_pub)
        remote_dir = f"/tmp/btrfs-remote-backup-{os.getpid()}-{uuid.uuid4().hex}"
        remote_setup = f"{remote_dir}/setup-remote.sh"
        remote_receiver = f"{remote_dir}/btrfs-remote-backup-helper"
        remote_pub = f"{remote_dir}/receiver.pub"
        remote_uninstall = f"{remote_dir}/uninstall-remote.sh"
        run(ssh + [shlex.join(["install", "-d", "-m", "700", remote_dir])])
        run(scp + [str(setup_script), f"{admin}:{remote_setup}"])
        run(scp + [str(receiver_script), f"{admin}:{remote_receiver}"])
        has_uninstall = uninstall_script.is_file()
        if has_uninstall:
            run(scp + [str(uninstall_script), f"{admin}:{remote_uninstall}"])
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
        if has_uninstall:
            setup_args.extend(["--uninstall-source", remote_uninstall])
        for key in required:
            setup_args.extend([f"--{key.replace('_', '-')}", str(retention[key])])
        if not remote_root:
            # The installer must run as root on the destination.
            setup_args = ["sudo", "-n"] + setup_args
        try:
            run(ssh + [shlex.join(setup_args)])
        finally:
            run(ssh + [shlex.join(["rm", "-rf", "--", remote_dir])], check=False)


@dataclass(frozen=True)
class RemoteSetupResult:
    """Outcome of one guided remote-setup run.

    ``destination`` holds the values that worked for provisioning and can be
    merged into the current configuration.  ``messages`` narrate the run and
    ``warnings`` collect non-fatal follow-ups (host-key pinning problems).
    ``errors`` hold a failing post-setup connection check: the receiver is
    installed but the setup is not complete and must not be reported as done.
    """

    destination: dict[str, object]
    messages: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()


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
        return [
            Translatable(
                "could not fetch the SSH host key for {host}: {error}", host=host, error=exc
            )
        ], None
    lines = [
        line
        for line in (result.stdout or "").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    if result.returncode != 0 or not lines:
        detail = (result.stderr or "").strip()
        return [
            Translatable(
                "ssh-keyscan returned no host key for {host}: {detail}",
                host=host,
                detail=detail or "no output",
            )
        ], None
    fingerprint = _host_key_fingerprint(lines[0])
    path = Path(known_hosts)
    try:
        existing = path.read_text() if path.is_file() else ""
    except OSError as exc:
        return [Translatable("could not read {path}: {error}", path=path, error=exc)], fingerprint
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
        return [
            Translatable("could not write {path}: {error}", path=path, error=exc)
        ], fingerprint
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
        raise ConfigError(Translatable("remote setup requires an SSH destination"))
    # Only the CLI and the GUI wizards provision a remote, so this is always
    # a user action; "incomplete" means installed but the check failed.
    with audited(
        "remote-setup",
        admin=admin,
        host=destination.host,
        port=destination.port,
        user=destination.user,
        path=destination.path,
    ) as record:
        result = _run_remote_setup(
            admin=admin,
            admin_key=admin_key,
            destination=destination,
            public_key=public_key,
            retention=retention,
            provision=provision,
            verify=verify,
            write_file=write_file,
            echo=echo,
        )
        if result.errors:
            record.outcome = "incomplete"
            record.details["error"] = result.errors[0]
    return result


def _run_remote_setup(
    *,
    admin: str,
    admin_key: Path | None,
    destination: Destination,
    public_key: Path,
    retention: dict[str, int],
    provision: Callable[..., None] | None,
    verify: Callable[[Destination], object] | None,
    write_file: Callable[[str, str], None] | None,
    echo: Callable[[str], None] | None,
) -> RemoteSetupResult:
    provision = provision or provision_remote
    provision(
        admin=admin,
        destination=destination,
        public_key=public_key,
        retention=retention,
        ssh_key=Path(admin_key).expanduser() if admin_key else None,
        echo=echo,
    )
    messages: list[str] = [
        Translatable("Remote receiver installed and retention policy persisted.")
    ]
    warnings: list[str] = []
    errors: list[str] = []
    if destination.known_hosts:
        pin_warnings, fingerprint = pin_host_key(
            str(destination.host),
            destination.port,
            destination.known_hosts,
            write_file=write_file,
        )
        if fingerprint:
            messages.append(
                Translatable(
                    "Destination host key ({fingerprint}) pinned to {path}.",
                    fingerprint=fingerprint,
                    path=destination.known_hosts,
                )
            )
        warnings.extend(pin_warnings)
    if verify is None:
        from .setup import test_destination_connection as verify
    try:
        verify(destination)
        messages.append(Translatable("Destination check after setup: OK"))
    except Exception as exc:  # noqa: BLE001 - a check problem is reported, not fatal
        errors.append(
            Translatable("destination check after setup failed: {error}", error=exc)
        )
    return RemoteSetupResult(
        destination=destination_values(destination),
        messages=tuple(messages),
        warnings=tuple(warnings),
        errors=tuple(errors),
    )
