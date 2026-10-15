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
from ..core.diskio import WriteMeter
from ..core.lock import RunLock
from ..core.remote import describe_destination, make_destination
from ..core.runner import Runner
from ..core.space import EMPTY_SPACE_FIELDS, DestinationSpace, load_space, space_cache_path
from ..core.transfer import TransferControl
from ..errors import ConfigError, LockError, summarize_error
from ..job import BackupJob, JobResult
from ..state import StateStore

log = logging.getLogger(__name__)


class DaemonState(StrEnum):
    IDLE = "idle"
    RUNNING = "running"
    ERROR = "error"
    NEEDS_ATTENTION = "needs-attention"
    PAUSED = "paused"
    #: No configuration file yet; the daemon waits for setup to write one.
    SETUP_REQUIRED = "setup-required"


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
    #: Bytes ``btrfs send`` has produced; before compression, unlike
    #: ``bytes_sent``, so it compares with ``stream_total``.
    stream_bytes: int = 0
    #: Estimated size of the send stream: "" (none), "estimating" or bytes.
    stream_total: str = ""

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
            "stream_bytes": str(self.stream_bytes),
            "stream_total": self.stream_total,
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
    #: Why the systemd timer does not follow the configured schedule ("" when
    #: it does): automatic backups are then off.
    schedule_error: str = ""
    #: True while the running transfer is held by the user (PauseTransfer).
    transfer_paused: bool = False
    #: Measures a local destination disk during a run; None otherwise.
    write_meter: WriteMeter | None = field(default=None, repr=False, compare=False)
    #: Space on the destination as last reported (cached, may be old).
    space: DestinationSpace | None = None

    def as_dict(self) -> dict[str, str]:
        # The transfer figures are included so a polling client can render
        # progress without depending on ProgressChanged signals.
        return {
            "state": self.state.value,
            "source": self.progress.source,
            "stage": self.progress.stage,
            "message": self.progress.message,
            "current": str(self.progress.current),
            "total": str(self.progress.total),
            "bytes_sent": str(self.progress.bytes_sent),
            "speed_bps": f"{self.progress.speed_bps:.0f}",
            "elapsed": f"{self.progress.elapsed:.1f}",
            "stream_bytes": str(self.progress.stream_bytes),
            "stream_total": self.progress.stream_total,
            "transfer_paused": "true" if self.transfer_paused else "false",
            # Read live rather than per progress event: the disk keeps
            # writing the page cache back after the stream has ended, e.g.
            # while finalize waits for it.  "" when not measurable.
            "disk_written": (
                str(self.write_meter.written()) if self.write_meter is not None else ""
            ),
            "last_success": self.last_success.isoformat() if self.last_success else "",
            "last_error": self.last_error,
            "paused_until": self.paused_until.isoformat() if self.paused_until else "",
            "ever_ran": "true" if self.ever_ran else "false",
            "destination_check": self.destination_check,
            "destination_error": self.destination_error,
            "schedule_error": self.schedule_error,
            **(self.space.as_dict() if self.space is not None else EMPTY_SPACE_FIELDS),
        }


Listener = Callable[[Status], None]


class JobManager:
    """Serialises backup runs and publishes status changes."""

    def __init__(
        self,
        config: Config,
        *,
        clock: Callable[[], datetime] = datetime.now,
        config_path: Path | None = None,
        configured: bool = True,
    ) -> None:
        self.config = config
        self.config_path = config_path
        #: False while ``config`` is only a placeholder because the file does
        #: not exist yet.  Nothing may run against the placeholder.
        self.configured = configured
        self.clock = clock
        self.status = Status(
            state=DaemonState.IDLE if configured else DaemonState.SETUP_REQUIRED
        )
        self._listeners: list[Listener] = []
        self._thread: threading.Thread | None = None
        self._active = threading.Event()
        self._control = TransferControl()
        self._lock = threading.Lock()
        self._destination_check_enabled = False
        self._check_generation = 0
        self._first_config = False
        self._schedule_lock = threading.Lock()
        self._schedule_thread: threading.Thread | None = None
        self._config_stamp = self._stat_config()
        self._space_stamp: tuple[tuple[int, int, int] | None, str] | None = None
        if configured:
            self._load_last_success()
            self.refresh_space()

    @classmethod
    def unconfigured(
        cls, config_path: Path, *, clock: Callable[[], datetime] = datetime.now
    ) -> JobManager:
        """A manager that waits for ``config_path`` to be written by setup.

        Exiting instead would make systemd restart the daemon every few
        seconds, and no client could reach it to learn that setup is needed.
        """
        return cls(Config(), clock=clock, config_path=config_path, configured=False)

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

    def interrupt_stale_runs(self) -> None:
        """Record runs a crashed daemon left behind as ``interrupted``.

        Without this they stay ``running`` in the history forever.  The run
        lock proves no other process (e.g. ``--oneshot``) is mid-run.
        """
        try:
            with RunLock(self.config.lock_path), StateStore(self.config.state_path) as state:
                count = state.interrupt_stale_runs(self.clock())
        except LockError:
            log.info("a backup run is in progress elsewhere; not touching its history")
            return
        except Exception:  # noqa: BLE001 - a fresh install has no database yet
            log.debug("could not check for interrupted runs", exc_info=True)
            return
        if count:
            log.warning("marked %d run(s) interrupted by a previous daemon stop", count)

    # ---- destination space -------------------------------------------------

    @property
    def space_cache(self) -> Path | None:
        return space_cache_path(self.config.state_path)

    def refresh_space(self) -> None:
        """Adopt the destination space cached by whichever process saw it last.

        The daemon's own jobs and checks write the cache, and so does the CLI
        (``check``, ``list``, ``prune``); comparing the file's stat keeps this
        cheap enough for every ``GetStatus`` poll.
        """
        path = self.space_cache
        if not self.configured or path is None:
            self.status.space = None
            return
        description = describe_destination(self.config.destination)
        try:
            st = path.stat()
            # Every save is a new inode (os.replace): two saves within the
            # mtime granularity still differ.
            file_stamp: tuple[int, int, int] | None = (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            file_stamp = None
        stamp = (file_stamp, description)
        if stamp == self._space_stamp:
            return
        self._space_stamp = stamp
        self.status.space = load_space(path, description) if file_stamp is not None else None

    # ---- destination health check -----------------------------------------

    def start_destination_check(self) -> None:
        """Check destination reachability in the background.

        The result is published in :attr:`Status.destination_check` so the
        tray and the status window can show setup problems (bad key, wrong
        permissions, unreachable host) even when no backup has run yet.
        """
        self._destination_check_enabled = True
        self._check_generation += 1
        self.status.destination_check = "pending"
        threading.Thread(
            target=self._check_destination,
            args=(self._check_generation,),
            name="destination-check",
            daemon=True,
        ).start()

    def _check_destination(self, generation: int | None = None) -> None:
        try:
            destination = make_destination(
                self.config.destination, Runner(), space_cache=self.space_cache
            )
            warnings = destination.check_reachable()
            result, error = "reachable", "\n".join(warnings)
        except Exception as exc:  # noqa: BLE001 - any failure is worth showing
            result, error = "failed", str(exc)
        # An SSH check can hang until its connect timeout; by then a newer
        # check (e.g. for a just-configured destination) may have reported.
        if generation is not None and generation != self._check_generation:
            log.debug("discarding an outdated destination check result")
            return
        self.status.destination_check = result
        self.status.destination_error = error
        self.refresh_space()
        self._publish()

    # ---- schedule ----------------------------------------------------------

    def apply_schedule(self) -> str:
        """Bring the systemd timer in line with the configured schedule.

        Returns "" or the reason it failed, which is also published as
        :attr:`Status.schedule_error`.  A placeholder configuration is never
        applied: its default schedule would enable the timer before setup.
        """
        if not self.configured:
            return ""
        from .scheduler import sync_timer

        with self._schedule_lock:
            schedule = self.config.schedule
            try:
                error = sync_timer(schedule)
            except Exception as exc:  # noqa: BLE001 - must not take the daemon down
                error = f"{type(exc).__name__}: {exc}"
            if error:
                log.error("automatic backups are not scheduled (%s): %s", schedule.mode, error)
            else:
                log.info("schedule applied: %s", schedule.mode)
            if error != self.status.schedule_error:
                self.status.schedule_error = error
                self._publish()
        return error

    def start_schedule_sync(self) -> None:
        """:meth:`apply_schedule` off the caller's thread.

        Called at startup and from configuration reloads on the event loop;
        ``systemctl`` must not hold up the bus.
        """
        if not self.configured:
            return
        self._schedule_thread = threading.Thread(
            target=self.apply_schedule, name="schedule-sync", daemon=True
        )
        self._schedule_thread.start()

    # ---- configuration -----------------------------------------------------

    def _stat_config(self) -> tuple[int, int, int] | None:
        if self.config_path is None:
            return None
        try:
            st = self.config_path.stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size, st.st_ino)

    def _reload_locked(self) -> Config | None:
        """Adopt the file on disk if it changed; returns the replaced config.

        The CLI setup, the wizards and the settings window write the file
        directly.  Without this the daemon would keep backing up to (and
        health-checking) the destination it was started with.  Caller holds
        ``self._lock``; never called during a run, so a job keeps one config.
        """
        if self.config_path is None or self.is_running:
            return None
        stamp = self._stat_config()
        if stamp is None or stamp == self._config_stamp:
            return None
        # Remember the stamp even when loading fails, so a broken file is
        # reported once rather than on every status poll.
        self._config_stamp = stamp
        from ..config import load_config

        try:
            config = load_config(self.config_path)
        except Exception as exc:  # noqa: BLE001 - keep running on the old config
            log.warning("cannot reload %s, keeping the loaded configuration: %s",
                        self.config_path, exc)
            return None
        old, self.config = self.config, config
        if not self.configured:
            self.configured = True
            self._first_config = True
            # Under the lock and before a run can start: the worker then
            # moves on to "running" from here, never from "setup required".
            self.status.state = DaemonState.PAUSED if self.is_paused else DaemonState.IDLE
            log.info("configuration found at %s; setup complete", self.config_path)
            return old
        log.info("configuration reloaded from %s", self.config_path)
        return old

    def _after_reload(self, old: Config | None) -> bool:
        if old is None:
            return False
        if self._first_config:
            # Check the new destination right away, so the tray can show its
            # health before the first backup.
            self._first_config = False
            self._load_last_success()
            self.status.destination_error = ""
            self.start_destination_check()
            self.start_schedule_sync()
            self._publish()
            return True
        if old.schedule != self.config.schedule:
            # E.g. the settings window wrote the file but SetSchedule failed.
            self.start_schedule_sync()
        if old.destination != self.config.destination and self._destination_check_enabled:
            # The published result belongs to the old destination.
            self.status.destination_error = ""
            self.start_destination_check()
            self._publish()
        return True

    def reload_config_if_changed(self) -> bool:
        """Pick up an edited configuration file while idle.  True if reloaded."""
        with self._lock:
            old = self._reload_locked()
        return self._after_reload(old)

    def update_config(self, config: Config) -> None:
        """Replace validated runtime configuration when the daemon is idle."""
        with self._lock:
            if self.is_running:
                raise RuntimeError("cannot change configuration during a backup")
            config.validate()
            if self.config_path is not None:
                from ..core.setup import config_to_dict, save_config_toml

                save_config_toml(config_to_dict(config), self.config_path)
                self._config_stamp = self._stat_config()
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
        """Stop the current run now.

        A running transfer is terminated and rolled back; remaining sources
        are skipped.  A run that is already finalizing completes that step
        first, so the received snapshot keeps its ``received_uuid``.
        """
        if not self.is_running:
            return False
        self._control.cancel.set()
        return True

    def pause_transfer(self) -> bool:
        """Hold the running transfer without aborting it.  False when idle."""
        if not self.is_running:
            return False
        self._control.pause.set()
        self.status.transfer_paused = True
        self._publish()
        return True

    def resume_transfer(self) -> bool:
        """Continue a transfer held by :meth:`pause_transfer`."""
        if not self.is_running:
            return False
        self._control.pause.clear()
        self.status.transfer_paused = False
        self._publish()
        return True

    def start(self, sources: Iterable[str] | None = None, *, force_full: bool = False) -> bool:
        """Kick off a backup in the background. Returns False if already busy."""
        with self._lock:
            if self.is_running:
                return False
            old = self._reload_locked()
            if not self.configured:
                raise ConfigError(
                    f"no configuration file at {self.config_path}; "
                    "run 'btrfs-remote-backup setup' first"
                )
            self._control = TransferControl()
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
        self._after_reload(old)
        return True

    def run_sync(
        self, sources: Iterable[str] | None = None, *, force_full: bool = False
    ) -> list[JobResult]:
        """Run in the calling thread -- used by tests and by ``--oneshot``."""
        self._control = TransferControl()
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
            self.status.write_meter = None
            self._active.clear()

    def _run_inner(self, names: list[str], force_full: bool) -> list[JobResult]:
        self.status.progress = Progress()
        self._set_state(DaemonState.RUNNING)
        results: list[JobResult] = []
        runner = Runner()
        btrfs = Btrfs(runner)
        destination = make_destination(
            self.config.destination, runner, space_cache=self.space_cache
        )
        self.status.write_meter = destination.write_meter()
        timestamp = self.clock().replace(microsecond=0)

        try:
            with RunLock(self.config.lock_path), StateStore(self.config.state_path) as state:
                for source in self._selected(names):
                    if self._control.cancelled:
                        log.info("run cancelled before %s", source.name)
                        break

                    def on_progress(
                        stage: str,
                        message: str,
                        bytes_sent: int = 0,
                        speed_bps: float = 0.0,
                        elapsed: float = 0.0,
                        stream_bytes: int = 0,
                        stream_total: str = "",
                        name=source.name,
                    ) -> None:
                        self.status.progress = Progress(
                            source=name,
                            stage=stage,
                            message=message,
                            bytes_sent=bytes_sent,
                            speed_bps=speed_bps,
                            elapsed=elapsed,
                            stream_bytes=stream_bytes,
                            stream_total=stream_total,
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
                        control=self._control,
                        write_meter=self.status.write_meter,
                    )
                    results.append(job.run())
        except LockError as exc:
            log.error("%s", exc)
            self.status.last_error = str(exc)
            self.status.progress = Progress()
            self.status.transfer_paused = False
            self._set_state(DaemonState.ERROR)
            return results

        self._finish(results)
        return results

    def _finish(self, results: list[JobResult]) -> None:
        self.status.progress = Progress()
        self.refresh_space()
        self.status.transfer_paused = False
        # A cancelled source is the user's decision, not a failure.
        results = [r for r in results if r.status != "cancelled"]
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
                f"{r.source}: {summarize_error(r.message or r.status)}" for r in failures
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
