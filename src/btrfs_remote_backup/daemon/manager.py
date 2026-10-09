"""Backup job manager.

Owns the "one job at a time" rule and the daemon's observable state.  It is
deliberately free of D-Bus so it can be unit-tested directly: the D-Bus layer
subscribes to it via :meth:`add_listener`.

Jobs run in a worker thread because the underlying work is blocking subprocess
I/O; the asyncio loop stays responsive for D-Bus calls (including Cancel).
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from pathlib import Path

from ..config import Config
from ..core.btrfs import Btrfs
from ..core.lock import RunLock
from ..core.remote import make_destination
from ..core.runner import Runner
from ..errors import LockError
from ..job import BackupJob, JobResult
from ..state import StateStore

log = logging.getLogger(__name__)


class DaemonState(StrEnum):
    IDLE = "idle"
    RUNNING = "running"
    ERROR = "error"
    NEEDS_ATTENTION = "needs-attention"
    PAUSED = "paused"


@dataclass
class Progress:
    """Snapshot of what the daemon is doing right now."""

    source: str = ""
    stage: str = ""
    message: str = ""
    current: int = 0
    total: int = 0
    #: Bytes transferred so far during an active transfer.
    bytes_sent: int = 0
    #: Instantaneous transfer speed in bytes/sec, 0 when idle.
    speed_bps: float = 0.0
    #: Elapsed seconds since the transfer started.
    elapsed: float = 0.0

    def as_dict(self) -> dict[str, str]:
        return {
            "source": self.source,
            "stage": self.stage,
            "message": self.message,
            "current": str(self.current),
            "total": str(self.total),
            "bytes_sent": str(self.bytes_sent),
            "speed_bps": f"{self.speed_bps:.0f}",
            "elapsed": f"{self.elapsed:.1f}",
        }


@dataclass
class Status:
    """Everything the tray needs to render itself."""

    state: DaemonState = DaemonState.IDLE
    progress: Progress = field(default_factory=Progress)
    last_success: datetime | None = None
    last_error: str = ""
    paused_until: datetime | None = None
    ever_ran: bool = False
    #: "" (not checked yet), "pending", "reachable" or "failed"
    destination_check: str = ""
    destination_error: str = ""

    def as_dict(self) -> dict[str, str]:
        return {
            "state": self.state.value,
            "source": self.progress.source,
            "stage": self.progress.stage,
            "message": self.progress.message,
            "current": str(self.progress.current),
            "total": str(self.progress.total),
            "last_success": self.last_success.isoformat() if self.last_success else "",
            "last_error": self.last_error,
            "paused_until": self.paused_until.isoformat() if self.paused_until else "",
            "ever_ran": "true" if self.ever_ran else "false",
            "destination_check": self.destination_check,
            "destination_error": self.destination_error,
        }


Listener = Callable[[Status], None]


def _config_dict(config: Config) -> dict[str, object]:
    """Serialize the validated runtime model for the canonical TOML writer."""

    destination = config.destination
    return {
        "version": config.version,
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
            "type": destination.type,
            "path": str(destination.path),
            "host": destination.host,
            "port": destination.port,
            "user": destination.user,
            "key": str(destination.key) if destination.key else None,
            "known_hosts": str(destination.known_hosts) if destination.known_hosts else None,
            "compression": destination.compression,
            "bandwidth_limit_kbps": destination.bandwidth_limit_kbps,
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


class JobManager:
    """Serialises backup runs and publishes status changes."""

    def __init__(
        self,
        config: Config,
        *,
        clock: Callable[[], datetime] = datetime.now,
        config_path: Path | None = None,
    ) -> None:
        self.config = config
        self.config_path = config_path
        self.clock = clock
        self.status = Status()
        self._listeners: list[Listener] = []
        self._thread: threading.Thread | None = None
        self._active = threading.Event()
        self._cancel = threading.Event()
        self._lock = threading.Lock()
        self._destination_check_enabled = False
        self._load_last_success()

    # ---- observation -----------------------------------------------------

    def add_listener(self, listener: Listener) -> None:
        self._listeners.append(listener)

    def _publish(self) -> None:
        for listener in list(self._listeners):
            try:
                listener(self.status)
            except Exception:  # noqa: BLE001 - a bad listener must not kill a run
                log.exception("status listener failed")

    def _set_state(self, state: DaemonState) -> None:
        self.status.state = state
        self._publish()

    def _load_last_success(self) -> None:
        try:
            with StateStore(self.config.state_path) as state:
                run = state.last_successful_run()
                if run:
                    self.status.last_success = run.finished or run.started
                self.status.ever_ran = bool(state.recent_runs(limit=1))
        except Exception:  # noqa: BLE001 - a fresh install has no database yet
            log.debug("no previous run history available")

    # ---- destination health check -----------------------------------------

    def start_destination_check(self) -> None:
        """Check destination reachability in the background.

        The result is published in :attr:`Status.destination_check` so the
        tray and the status window can show setup problems (bad key, wrong
        permissions, unreachable host) even when no backup has run yet.
        """
        self._destination_check_enabled = True
        self.status.destination_check = "pending"
        threading.Thread(
            target=self._check_destination, name="destination-check", daemon=True
        ).start()

    def _check_destination(self) -> None:
        try:
            destination = make_destination(self.config.destination, Runner())
            warnings = destination.check_reachable()
            self.status.destination_check = "reachable"
            self.status.destination_error = "\n".join(warnings)
        except Exception as exc:  # noqa: BLE001 - any failure is worth showing
            self.status.destination_check = "failed"
            self.status.destination_error = str(exc)
        self._publish()

    def update_config(self, config: Config) -> None:
        """Replace validated runtime configuration when the daemon is idle."""
        with self._lock:
            if self.is_running:
                raise RuntimeError("cannot change configuration during a backup")
            config.validate()
            if self.config_path is not None:
                from ..core.setup import save_config_toml

                save_config_toml(_config_dict(config), self.config_path)
            self.config = config

    def update_retention(self, policy) -> None:
        self.update_config(replace(self.config, retention=policy))

    # ---- pause -----------------------------------------------------------

    def pause(self, until: datetime | None) -> None:
        """Suspend automatic runs. ``None`` pauses indefinitely."""
        self.status.paused_until = until
        if self.status.state == DaemonState.IDLE:
            self._set_state(DaemonState.PAUSED)
        else:
            self._publish()

    def resume(self) -> None:
        self.status.paused_until = None
        if self.status.state == DaemonState.PAUSED:
            self._set_state(DaemonState.IDLE)
        else:
            self._publish()

    @property
    def is_paused(self) -> bool:
        if self.status.state == DaemonState.PAUSED:
            return True
        until = self.status.paused_until
        return until is not None and self.clock() < until

    def clear_expired_pause(self) -> None:
        until = self.status.paused_until
        if until is not None and self.clock() >= until:
            self.resume()

    # ---- running ---------------------------------------------------------

    @property
    def is_running(self) -> bool:
        """True while a run is in progress, threaded or synchronous."""
        return self._active.is_set()

    def cancel(self) -> bool:
        """Ask the current run to stop after the current source."""
        if not self.is_running:
            return False
        self._cancel.set()
        return True

    def start(self, sources: Iterable[str] | None = None, *, force_full: bool = False) -> bool:
        """Kick off a backup in the background. Returns False if already busy."""
        with self._lock:
            if self.is_running:
                return False
            self._cancel.clear()
            # Set before the thread starts, so an immediately following start()
            # cannot slip in before the worker marks itself active.
            self._active.set()
            self._thread = threading.Thread(
                target=self._run,
                args=(list(sources or []), force_full),
                name="backup-run",
                daemon=True,
            )
            try:
                self._thread.start()
            except BaseException:
                self._active.clear()
                raise
            return True

    def run_sync(
        self, sources: Iterable[str] | None = None, *, force_full: bool = False
    ) -> list[JobResult]:
        """Run in the calling thread -- used by tests and by ``--oneshot``."""
        return self._run(list(sources or []), force_full)

    def _selected(self, names: list[str]):
        if not names:
            return self.config.enabled_sources()
        return [self.config.source_by_name(name) for name in names]

    def _run(self, names: list[str], force_full: bool) -> list[JobResult]:
        self._active.set()  # no-op when start() already set it
        try:
            return self._run_inner(names, force_full)
        finally:
            self._active.clear()

    def _run_inner(self, names: list[str], force_full: bool) -> list[JobResult]:
        self.status.progress = Progress()
        self._set_state(DaemonState.RUNNING)
        results: list[JobResult] = []
        runner = Runner()
        btrfs = Btrfs(runner)
        destination = make_destination(self.config.destination, runner)
        timestamp = self.clock().replace(microsecond=0)

        try:
            with RunLock(self.config.lock_path), StateStore(self.config.state_path) as state:
                # Persist the policy on a remote destination before the first
                # stream.  This makes the first backup honor the user's setup
                # choice instead of silently using a remote default.
                destination.set_retention(self.config.retention)
                for source in self._selected(names):
                    if self._cancel.is_set():
                        log.info("run cancelled before %s", source.name)
                        break

                    def on_progress(
                        stage: str,
                        message: str,
                        bytes_sent: int = 0,
                        speed_bps: float = 0.0,
                        elapsed: float = 0.0,
                        name=source.name,
                    ) -> None:
                        self.status.progress = Progress(
                            source=name,
                            stage=stage,
                            message=message,
                            bytes_sent=bytes_sent,
                            speed_bps=speed_bps,
                            elapsed=elapsed,
                        )
                        self._publish()

                    job = BackupJob(
                        config=self.config,
                        source=source,
                        btrfs=btrfs,
                        destination=destination,
                        state=state,
                        timestamp=timestamp,
                        force_full=force_full,
                        on_progress=on_progress,
                    )
                    results.append(job.run())
        except LockError as exc:
            log.error("%s", exc)
            self.status.last_error = str(exc)
            self.status.progress = Progress()
            self._set_state(DaemonState.ERROR)
            return results

        self._finish(results)
        return results

    def _finish(self, results: list[JobResult]) -> None:
        self.status.progress = Progress()
        if results:
            self.status.ever_ran = True
            if self._destination_check_enabled:
                # Keep the published health info fresh after every run.
                self.start_destination_check()
        failures = [r for r in results if not r.ok]
        if not results:
            self._set_state(DaemonState.PAUSED if self.is_paused else DaemonState.IDLE)
            return
        if failures:
            attention = all(r.status == "needs-full-send" for r in failures)
            self.status.last_error = "; ".join(
                f"{r.source}: {(r.message or r.status).splitlines()[0]}" for r in failures
            )
            self._set_state(
                DaemonState.NEEDS_ATTENTION if attention else DaemonState.ERROR
            )
        else:
            self.status.last_error = ""
            self.status.last_success = self.clock()
            self._set_state(DaemonState.PAUSED if self.is_paused else DaemonState.IDLE)

    # ---- queries ---------------------------------------------------------

    def staleness_warning(self, max_age_hours: int = 48) -> bool:
        """True when the last successful backup is uncomfortably old."""
        if self.status.last_success is None:
            return True
        age = self.clock() - self.status.last_success
        return age.total_seconds() > max_age_hours * 3600
