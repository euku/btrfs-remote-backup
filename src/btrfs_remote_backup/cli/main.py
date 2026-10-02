"""``btrfs-remote-backup`` command line interface.

Milestone M0: behaviour parity with the original shell script, plus dry-run,
status and inventory subcommands.  The GUI milestones will drive the same
:mod:`btrfs_remote_backup.job` code through the daemon.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import datetime
from pathlib import Path

from .. import __version__
from ..config import Config, load_config
from ..core.btrfs import Btrfs
from ..core.lock import RunLock
from ..core.remote import make_destination
from ..core.retention import plan_local_retention, plan_retention
from ..core.runner import Runner
from ..errors import BtrfsRemoteBackupError, ConfigError, LockError
from ..job import BackupJob, JobResult
from ..state import StateStore

log = logging.getLogger("btrfs-remote-backup")


class ColourFormatter(logging.Formatter):
    """Colourised log output, matching the original script's levels."""

    COLOURS = {
        logging.DEBUG: "\033[0;34m",
        logging.INFO: "\033[0m",
        logging.WARNING: "\033[1;33m",
        logging.ERROR: "\033[0;31m",
        logging.CRITICAL: "\033[0;31m",
    }
    RESET = "\033[0m"

    def __init__(self, use_colour: bool) -> None:
        super().__init__("[%(asctime)s] [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
        self.use_colour = use_colour

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        if not self.use_colour:
            return text
        return f"{self.COLOURS.get(record.levelno, '')}{text}{self.RESET}"


def setup_logging(verbosity: int, quiet: bool) -> None:
    level = logging.WARNING if quiet else (logging.DEBUG if verbosity else logging.INFO)
    handler = logging.StreamHandler(sys.stderr)
    use_colour = sys.stderr.isatty() and os.environ.get("NO_COLOR") is None
    handler.setFormatter(ColourFormatter(use_colour))
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)


def require_root(dry_run: bool) -> None:
    if dry_run:
        return
    if os.geteuid() != 0:
        raise BtrfsRemoteBackupError(
            "btrfs snapshot operations require root; re-run with sudo "
            "(or use --dry-run to preview)"
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="btrfs-remote-backup",
        description="Incremental Btrfs backups to a remote or attached Btrfs disk.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument(
        "-c", "--config", type=Path, default=None, help="path to config.toml"
    )
    parser.add_argument("-v", "--verbose", action="count", default=0)
    parser.add_argument("-q", "--quiet", action="store_true")

    sub = parser.add_subparsers(dest="command", required=True)

    setup_p = sub.add_parser("setup", help="run the onboarding setup wizard")
    setup_p.add_argument("--gui", action="store_true", help="launch the Qt GUI wizard")

    backup = sub.add_parser("backup", help="run a backup of one or all sources")
    backup.add_argument(
        "sources", nargs="*", help="source names (default: all enabled sources)"
    )
    backup.add_argument(
        "--full",
        action="store_true",
        help="force a full send even if an incremental parent exists",
    )
    backup.add_argument(
        "-n", "--dry-run", action="store_true", help="show what would happen"
    )

    status = sub.add_parser("status", help="show last run per source")
    status.add_argument("-n", "--limit", type=int, default=10)

    listing = sub.add_parser("list", help="list snapshots on both sides")
    listing.add_argument("sources", nargs="*")

    prune = sub.add_parser("prune", help="apply the retention policy without backing up")
    prune.add_argument("sources", nargs="*")
    prune.add_argument("-n", "--dry-run", action="store_true")

    sub.add_parser("check", help="validate config and destination reachability")

    sub.add_parser("config", help="print the effective configuration")

    snapshots = sub.add_parser("snapshots", help="list restorable snapshots")
    snapshots.add_argument("source")

    browse = sub.add_parser("browse", help="list files inside a snapshot")
    browse.add_argument("source")
    browse.add_argument("snapshot")
    browse.add_argument("path", nargs="?", default="")

    restore = sub.add_parser("restore", help="restore files from a snapshot")
    restore.add_argument("source")
    restore.add_argument("snapshot")
    restore.add_argument("paths", nargs="+", help="paths relative to the snapshot root")
    restore.add_argument("-t", "--target", type=Path, default=None)
    restore.add_argument(
        "--overwrite",
        action="store_true",
        help="restore in place instead of into a new folder",
    )

    restore_subvol = sub.add_parser(
        "restore-subvolume", help="send a whole snapshot back from the destination"
    )
    restore_subvol.add_argument("source")
    restore_subvol.add_argument("snapshot")

    bootstrap = sub.add_parser(
        "bootstrap", help="bare-metal restore onto a freshly prepared filesystem"
    )
    bootstrap.add_argument("target", type=Path, help="mounted target filesystem")
    bootstrap.add_argument("sources", nargs="*")
    bootstrap.add_argument("-n", "--dry-run", action="store_true")

    return parser


def load(args: argparse.Namespace) -> Config:
    return load_config(args.config)


def _context(config: Config, dry_run: bool):
    runner = Runner(dry_run=dry_run)
    btrfs = Btrfs(runner)
    destination = make_destination(config.destination, runner)
    return runner, btrfs, destination


def _selected_sources(config: Config, names: list[str]):
    if not names:
        return config.enabled_sources()
    return [config.source_by_name(name) for name in names]


def cmd_setup(args: argparse.Namespace) -> int:
    if args.gui:
        try:
            from PyQt6.QtWidgets import QApplication

            from ..gui.wizard import WizardWindow

            app = QApplication(sys.argv)
            wizard = WizardWindow()
            wizard.show()
            return app.exec()
        except ImportError:
            log.error("PyQt6 is required for the GUI setup wizard")
            return 1

    from ..core.setup import PRESETS, detect_subvolumes, save_config_toml

    sources, warnings = detect_subvolumes()
    print("=== Btrfs Remote Backup Setup ===")
    if warnings:
        print("\nWarnings:")
        for w in warnings:
            print(f"  * {w}")
    print("\nDetected subvolumes:")
    for src in sources:
        print(f"  - {src['name']} ({src['subvolume']})")

    sources_data = [
        {"subvolume": str(s["subvolume"]), "name": str(s["name"]), "enabled": True}
        for s in sources
    ]
    if not sources_data:
        sources_data = [{"subvolume": "/", "name": "root", "enabled": True}]

    preset_name = "balanced"
    data = {
        "version": 1,
        "schedule": PRESETS[preset_name]["schedule"],
        "sources": sources_data,
        "destination": {
            "type": "ssh",
            "host": "backup.example.com",
            "path": "/mnt/backup-disk/btrfs-remote-backup",
            "key": "/var/lib/btrfs-remote-backup/id_ed25519",
        },
        "retention": PRESETS[preset_name]["retention"],
        "local_retention": PRESETS[preset_name]["local_retention"],
        "behaviour": {"allow_full_send": "ask", "notify": "errors"},
    }

    config_path = args.config or Path("/etc/btrfs-remote-backup/config.toml")
    save_config_toml(data, config_path)
    print(f"\nWrote setup configuration to {config_path}")
    return 0


def cmd_backup(args: argparse.Namespace, config: Config) -> int:
    require_root(args.dry_run)
    _, btrfs, destination = _context(config, args.dry_run)
    sources = _selected_sources(config, args.sources)
    if not sources:
        log.warning("no enabled sources to back up")
        return 0

    timestamp = datetime.now().replace(microsecond=0)
    log.info("=== Starting backup run [%s] ===", timestamp.isoformat(" "))

    results: list[JobResult] = []
    try:
        with RunLock(config.lock_path), StateStore(config.state_path) as state:
            for source in sources:
                job = BackupJob(
                    config=config,
                    source=source,
                    btrfs=btrfs,
                    destination=destination,
                    state=state,
                    timestamp=timestamp,
                    dry_run=args.dry_run,
                    force_full=args.full,
                )
                results.append(job.run())
    except LockError as exc:
        log.error("%s", exc)
        return 2

    failures = 0
    for result in results:
        if result.ok:
            log.info(
                "%s: OK (%s%s)",
                result.source,
                result.strategy,
                f", parent {result.parent_name}" if result.parent_name else "",
            )
        else:
            failures += 1
            log.error("%s: %s -- %s", result.source, result.status, result.message)

    log.info("=== Backup run finished ===")
    return 1 if failures else 0


def cmd_status(args: argparse.Namespace, config: Config) -> int:
    with StateStore(config.state_path) as state:
        runs = state.recent_runs(limit=args.limit)
        if not runs:
            print("No backup runs recorded yet.")
            return 0
        print(f"{'SOURCE':<12} {'STARTED':<20} {'STATUS':<16} {'STRATEGY':<12} DETAIL")
        for run in runs:
            detail = run.message or run.snapshot or ""
            print(
                f"{run.source:<12} {run.started:%Y-%m-%d %H:%M:%S}  "
                f"{run.status:<16} {run.strategy or '-':<12} "
                f"{detail.splitlines()[0] if detail else ''}"
            )
    return 0


def cmd_list(args: argparse.Namespace, config: Config) -> int:
    _, btrfs, destination = _context(config, dry_run=True)
    for source in _selected_sources(config, args.sources):
        print(f"== {source.name} ({source.subvolume}) ==")
        local_dir = config.snapshot_base / source.name
        local = [p.name for p in btrfs.list_snapshot_dirs(local_dir)]
        remote = destination.list_snapshot_names(source.name)
        print(f"  local  ({len(local)}): {', '.join(local) or '-'}")
        print(f"  remote ({len(remote)}): {', '.join(remote) or '-'}")
    return 0


def cmd_prune(args: argparse.Namespace, config: Config) -> int:
    require_root(args.dry_run)
    _, btrfs, destination = _context(config, args.dry_run)
    now = datetime.now()
    exit_code = 0
    with StateStore(config.state_path) as state:
        for source in _selected_sources(config, args.sources):
            remote = destination.list_snapshots(source.name)
            plan = plan_retention(remote, config.retention, now)
            print(f"== {source.name}: remote ==")
            for snapshot in plan.delete:
                print(f"  delete {snapshot.name}  ({plan.reasons[snapshot.name]})")
                if not args.dry_run:
                    destination.delete_snapshot(snapshot.path)
                    state.forget_snapshot(source.name, snapshot.name, snapshot.location)
            if plan.is_noop:
                print("  nothing to prune")

            local_dir = config.snapshot_base / source.name
            local_snaps = []
            from ..core.snapshots import Snapshot

            for path in btrfs.list_snapshot_dirs(local_dir):
                snapshot = Snapshot.from_path(source.name, path)
                if snapshot:
                    local_snaps.append(snapshot)
            local_plan = plan_local_retention(
                local_snaps, config.local_retention.keep_snapshots
            )
            print(f"== {source.name}: local ==")
            for snapshot in local_plan.delete:
                print(f"  delete {snapshot.name}")
                if not args.dry_run:
                    btrfs.delete(snapshot.path)
                    state.forget_snapshot(source.name, snapshot.name, "local")
            if local_plan.is_noop:
                print("  nothing to prune")
    return exit_code


def cmd_check(args: argparse.Namespace, config: Config) -> int:
    _, btrfs, destination = _context(config, dry_run=True)
    problems = 0
    print(f"config version {config.version}: OK")
    for source in config.sources:
        marker = "enabled" if source.enabled else "disabled"
        exists = source.subvolume.exists()
        print(f"  source {source.name} -> {source.subvolume} [{marker}]"
              f"{'' if exists else '  MISSING'}")
        if source.enabled and not exists:
            problems += 1
    try:
        destination.check_reachable()
        print(f"destination {destination.describe()}: reachable")
    except BtrfsRemoteBackupError as exc:
        print(f"destination {destination.describe()}: FAILED\n  {exc}")
        problems += 1
    # Daemon health check (best-effort).  We only flag it as a problem when
    # the unit file exists and systemd is reachable but the service isn't
    # active; on systems without systemd (containers, the test sandbox,
    # non-systemd distros) or on machines where the unit has never been
    # installed (LoadState=not-found) we print an informational line so the
    # user knows, but do NOT fail the check -- `btrfs-remote-backup check`
    # is primarily for validating config and destination reachability.
    daemon_state = ""
    try:
        import shutil
        if shutil.which("systemctl"):
            from ..core.sysd import daemon_diagnostic
            diag = daemon_diagnostic()
            first_line = diag.splitlines()[0] if diag else ""
            if "Failed to connect to bus" in diag:
                # systemd isn't reachable in this session (container, etc.).
                pass
            elif "LoadState=not-found" in first_line:
                print("daemon: unit not installed (normal for manual/CLI-only runs)")
            elif "ActiveState=active" in first_line and "SubState=running" in first_line:
                print("daemon: running")
            else:
                print("daemon: NOT RUNNING")
                print("  " + diag.replace("\n", "\n  "))
                daemon_state = "failed"
    except Exception as exc:  # noqa: BLE001
        print(f"daemon: could not query ({exc})")
    problems += 1 if daemon_state == "failed" else 0
    return 1 if problems else 0


def cmd_config(args: argparse.Namespace, config: Config) -> int:
    dest = config.destination
    print(f"version           = {config.version}")
    print(f"snapshot_base     = {config.snapshot_base}")
    print(f"state             = {config.state_path}")
    print(f"lock              = {config.lock_path}")
    print(f"destination       = {make_destination(dest, Runner()).describe()}")
    print(f"compression       = {dest.compression}")
    print(f"bandwidth_limit   = {dest.bandwidth_limit_kbps} kbps")
    print(f"allow_full_send   = {config.behaviour.allow_full_send}")
    print(f"schedule          = {config.schedule.mode}")
    print("sources:")
    for source in config.sources:
        print(f"  - {source.name}: {source.subvolume} "
              f"({'enabled' if source.enabled else 'disabled'})")
    r = config.retention
    print("retention (remote):")
    print(f"  keep_all_hours={r.keep_all_hours} hourly={r.keep_hourly} "
          f"daily={r.keep_daily} weekly={r.keep_weekly} "
          f"monthly={r.keep_monthly} yearly={r.keep_yearly}")
    print(f"retention (local): keep_snapshots={config.local_retention.keep_snapshots}")
    return 0


def cmd_snapshots(args: argparse.Namespace, config: Config) -> int:
    from ..restore import RestoreService

    service = RestoreService(config)
    snapshots = service.list_snapshots(args.source)
    if not snapshots:
        print(f"No snapshots for {args.source}.")
        return 0
    print(f"{'SNAPSHOT':<22} {'CREATED':<20} UUID")
    for snapshot in snapshots:
        print(
            f"{snapshot.name:<22} {snapshot.created:%Y-%m-%d %H:%M:%S}  "
            f"{(snapshot.uuid or '-')[:36]}"
        )
    return 0


def cmd_browse(args: argparse.Namespace, config: Config) -> int:
    from ..restore import RestoreService

    service = RestoreService(config)
    entries = service.browse(args.source, args.snapshot, args.path)
    for entry in entries:
        kind = "d" if entry.is_dir else "-"
        size = "" if entry.is_dir else str(entry.size)
        print(f"{kind} {size:>12}  {entry.modified:%Y-%m-%d %H:%M}  {entry.path}")
    return 0


def cmd_restore(args: argparse.Namespace, config: Config) -> int:
    from ..restore import RestoreService

    service = RestoreService(config)
    result = service.restore_paths(
        args.source,
        args.snapshot,
        args.paths,
        args.target,
        overwrite=args.overwrite,
    )
    log.info("restored %d item(s) to %s", len(result.restored), result.destination)
    return 0


def cmd_restore_subvolume(args: argparse.Namespace, config: Config) -> int:
    require_root(False)
    from ..restore import RestoreService

    service = RestoreService(config)
    path = service.restore_subvolume(args.source, args.snapshot)
    log.info("restored subvolume to %s", path)
    print(
        f"{path}\n\nThis is a read-only received subvolume. To use it, take a "
        f"writable snapshot of it and update /etc/fstab or the default subvolume."
    )
    return 0


def cmd_bootstrap(args: argparse.Namespace, config: Config) -> int:
    require_root(args.dry_run)
    from ..restore.bootstrap import BootstrapRestore

    bootstrap = BootstrapRestore(config, args.target)
    plan = bootstrap.plan(args.sources or None)
    print(plan.describe())
    if args.dry_run:
        print("\n(dry run: nothing was transferred)")
        return 0
    bootstrap.execute(plan)
    print()
    print(bootstrap.next_steps(plan))
    return 0


COMMANDS = {
    "backup": cmd_backup,
    "status": cmd_status,
    "list": cmd_list,
    "prune": cmd_prune,
    "check": cmd_check,
    "config": cmd_config,
    "snapshots": cmd_snapshots,
    "browse": cmd_browse,
    "restore": cmd_restore,
    "restore-subvolume": cmd_restore_subvolume,
    "bootstrap": cmd_bootstrap,
}


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    setup_logging(args.verbose, args.quiet)

    if args.command == "setup":
        return cmd_setup(args)

    try:
        config = load(args)
        return COMMANDS[args.command](args, config)
    except ConfigError as exc:
        log.error("configuration error: %s", exc)
        return 3
    except BtrfsRemoteBackupError as exc:
        log.error("%s", exc)
        return 1
    except KeyboardInterrupt:  # pragma: no cover
        log.warning("interrupted")
        return 130


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
