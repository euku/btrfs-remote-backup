"""``btrfs-remote-backup-daemon`` entry point.

Runs an asyncio loop owning the system-bus service.  Backup work happens in a
worker thread (see :class:`JobManager`), so Cancel and status queries stay
responsive during a multi-hour transfer.

The long-lived service owns every backup job.  ``--trigger`` is what the
systemd *timer* runs: it asks that service over D-Bus to start the scheduled
backup, so timer, tray and CLI share one lock and one state.  ``--oneshot``
runs a single backup in-process and exits.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from pathlib import Path

from .. import __version__
from ..config import DEFAULT_CONFIG_PATH, load_config
from ..errors import BtrfsRemoteBackupError, summarize_error
from ..i18n import _, setup_i18n
from ..journal import setup_logging as journal_setup_logging
from .manager import JobManager
from .notify import notify, should_notify
from .scheduler import should_run_now

log = logging.getLogger("btrfs-remote-backup-daemon")


def setup_logging(verbose: bool, identifier: str = "btrfs-remote-backup-daemon") -> None:
    """Log to the journal: natively when systemd started us (stderr is then
    the journal anyway), otherwise to stderr *and* the journal, so a manual
    ``--oneshot`` run is recorded too."""
    level = logging.DEBUG if verbose else logging.INFO
    journal_setup_logging(identifier, console_level=level, journal_level=level)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="btrfs-remote-backup-daemon",
        description="Background service for btrfs-remote-backup.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("-c", "--config", type=Path, default=None)
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument(
        "--oneshot",
        action="store_true",
        help="run one backup directly (legacy/manual diagnostic mode)",
    )
    parser.add_argument(
        "--trigger",
        action="store_true",
        help="ask the running daemon to run its scheduled job and exit",
    )
    parser.add_argument(
        "--ignore-conditions",
        action="store_true",
        help="run even on battery or a metered connection",
    )
    parser.add_argument(
        "--no-polkit",
        action="store_true",
        help="skip polkit checks (for systems without polkit)",
    )
    parser.add_argument(
        "--session-bus",
        action="store_true",
        help="use the session bus instead of the system bus (development)",
    )
    return parser


async def serve(args: argparse.Namespace, manager: JobManager) -> int:
    """Own the bus name and stay alive until signalled."""
    from dbus_fast import BusType
    from dbus_fast.aio import MessageBus

    from .authz import PolkitAuthorizer
    from .dbus_service import BUS_NAME, OBJECT_PATH, RemoteBackupInterface, remember_caller

    bus_type = BusType.SESSION if args.session_bus else BusType.SYSTEM
    bus = await MessageBus(bus_type=bus_type).connect()
    # Before anything is exported: every call must reach polkit with its
    # caller, never with the daemon itself (see authz.py).
    bus.add_message_handler(remember_caller)

    authorizer = PolkitAuthorizer(bus=bus, enabled=not args.no_polkit)
    interface = RemoteBackupInterface(manager, authorizer)
    bus.export(OBJECT_PATH, interface)
    await bus.request_name(BUS_NAME)
    log.info("listening on %s (%s bus)", BUS_NAME, "session" if args.session_bus else "system")

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    async def expire_pauses() -> None:
        while not stop.is_set():
            manager.clear_expired_pause()
            # Clients reload on every call; this covers a daemon nobody asks,
            # e.g. one waiting for its first configuration.
            manager.reload_config_if_changed()
            try:
                await asyncio.wait_for(stop.wait(), timeout=60)
            except TimeoutError:
                continue

    ticker = asyncio.create_task(expire_pauses())
    stopped = asyncio.create_task(stop.wait())
    disconnected = asyncio.create_task(bus.wait_for_disconnect())
    await asyncio.wait({stopped, disconnected}, return_when=asyncio.FIRST_COMPLETED)
    ticker.cancel()
    if not stop.is_set():
        # Without the bus nobody can reach the daemon, yet systemd would still
        # report it as running.  Exit with an error so Restart=on-failure
        # brings it back instead of leaving an unreachable process behind.
        stopped.cancel()
        reason = disconnected.exception() if not disconnected.cancelled() else None
        detail = f" ({str(reason) or type(reason).__name__})" if reason else ""
        log.error("lost the D-Bus connection%s; exiting", detail)
        return 1
    disconnected.cancel()
    log.info("shutting down")
    try:
        bus.disconnect()
    except Exception as exc:  # noqa: BLE001
        log.debug("bus disconnect error during shutdown ignored: %s", exc)
    return 0


async def trigger_daemon(args: argparse.Namespace) -> int:
    """Send the timer event to the long-lived system daemon."""
    from dbus_fast import BusType
    from dbus_fast.aio import MessageBus

    bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    try:
        introspection = await bus.introspect("org.btrfs.RemoteBackup1", "/org/btrfs/RemoteBackup1")
        proxy = bus.get_proxy_object(
            "org.btrfs.RemoteBackup1", "/org/btrfs/RemoteBackup1", introspection
        )
        interface = proxy.get_interface("org.btrfs.RemoteBackup1")
        await interface.call_start_scheduled_backup(args.ignore_conditions)
    finally:
        bus.disconnect()
    return 0


def run_oneshot(args: argparse.Namespace, manager: JobManager) -> int:
    config = manager.config
    if not args.ignore_conditions:
        allowed, reason = should_run_now(config)
        if not allowed:
            log.info("skipping scheduled run: %s", reason)
            return 0
    if manager.is_paused:
        log.info("skipping scheduled run: backups are paused")
        return 0

    results = manager.run_sync()
    failures = [r for r in results if not r.ok]
    policy = config.behaviour.notify
    # Notifications follow the configured language; the journal stays English.
    setup_i18n(config.language)
    if failures and should_notify(policy, is_error=True):
        notify(
            _("Backup failed"),
            "; ".join(f"{r.source}: {summarize_error(r.message or r.status)}" for r in failures),
            is_error=True,
        )
    elif not failures and results and should_notify(policy, is_error=False):
        notify(
            _("Backup complete"),
            _("{count} source(s) backed up").format(count=len(results)),
        )
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    # The timer's short-lived trigger gets its own identifier so it is not
    # mistaken for the resident service in ``journalctl -t``.
    setup_logging(
        args.verbose,
        "btrfs-remote-backup-trigger" if args.trigger else "btrfs-remote-backup-daemon",
    )
    try:
        if args.trigger:
            return asyncio.run(trigger_daemon(args))
        config_path = args.config or DEFAULT_CONFIG_PATH
        if not args.oneshot and not config_path.exists():
            # Before setup: stay on the bus and report "setup required".
            # Exiting would only make systemd restart us every few seconds,
            # and clients would find nobody to ask.  The configuration is
            # adopted as soon as setup writes it.
            log.warning("no configuration at %s; waiting for setup", config_path)
            return asyncio.run(serve(args, JobManager.unconfigured(config_path)))
        config = load_config(args.config)
        manager = JobManager(config, config_path=config_path)
        if args.oneshot:
            return run_oneshot(args, manager)
        manager.interrupt_stale_runs()
        # Publish destination health so the tray/status window can show setup
        # problems even before the first backup run.
        manager.start_destination_check()
        # The configuration decides the schedule; the timer is only its
        # mechanism and is (re-)enabled here, not by installation or setup.
        manager.start_schedule_sync()
        return asyncio.run(serve(args, manager))
    except BtrfsRemoteBackupError as exc:
        log.error("%s", exc)
        return 1
    except KeyboardInterrupt:  # pragma: no cover
        return 130


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
