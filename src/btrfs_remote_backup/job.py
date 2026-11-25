"""Backup job orchestration.

One :class:`BackupJob` run corresponds to one source subvolume and follows these
stages: preflight, snapshot, resolve parent, transfer, finalize, retention,
report.

Progress is reported through a callback rather than printed, so the M1 daemon
can forward the same events over D-Bus without touching this module.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .config import Config, Source
from .core.btrfs import Btrfs
from .core.diskio import WriteMeter
from .core.estimate import SendSizeEstimate
from .core.parents import ParentMatch, explain_no_parent, resolve_parent
from .core.remote import DestinationBackend
from .core.retention import plan_local_retention, plan_retention
from .core.snapshots import Snapshot, format_timestamp
from .core.transfer import (
    TransferControl,
    TransferCounters,
    build_pipeline,
    render_pipeline,
    run_pipeline,
)
from .core.transfer import (
    format_bytes as _format_bytes,
)
from .core.transfer import (
    format_duration as _format_duration,
)
from .core.transfer import (
    format_speed as _format_speed,
)
from .errors import BackupCancelled, BtrfsError, FullSendRequired, TransferError
from .state import StateStore

log = logging.getLogger(__name__)

# (stage, message, bytes_sent, speed_bps, elapsed[, stream_bytes, stream_total])
# During the transfer the two extra arguments carry the bytes btrfs send has
# produced and its estimated total: "" (no estimate), "estimating" or a number.
ProgressCallback = Callable[..., None]

#: ``stream_total`` while ``btrfs send --no-data`` is still running.
ESTIMATING = "estimating"


@dataclass
class JobResult:
    source: str
    status: str
    strategy: str = "unknown"
    snapshot_name: str | None = None
    parent_name: str | None = None
    pruned_remote: tuple[str, ...] = ()
    pruned_local: tuple[str, ...] = ()
    message: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == "success"


@dataclass
class BackupJob:
    config: Config
    source: Source
    btrfs: Btrfs
    destination: DestinationBackend
    state: StateStore
    timestamp: datetime
    dry_run: bool = False
    force_full: bool = False
    on_progress: ProgressCallback | None = field(default=None, repr=False)
    #: Cancels or pauses the run from another thread (the daemon's D-Bus loop).
    control: TransferControl | None = field(default=None, repr=False)
    #: Bytes reaching a local destination disk; adds the real write rate to
    #: the progress message (see core/diskio.py).
    write_meter: WriteMeter | None = field(default=None, repr=False)
    #: Size of the send stream so far, for the run history (also of failed or
    #: cancelled runs); None when no byte-counting transfer ran.
    bytes_sent: int | None = field(default=None, init=False, repr=False)

    # ---- helpers ---------------------------------------------------------

    def _progress(
        self,
        stage: str,
        message: str,
        *,
        bytes_sent: int = 0,
        speed_bps: float = 0.0,
        elapsed: float = 0.0,
    ) -> None:
        log.info("[%s] %s: %s", self.source.name, stage, message)
        if self.on_progress:
            self.on_progress(stage, message, bytes_sent, speed_bps, elapsed)

    def _check_cancelled(self) -> None:
        """Stop between stages when the user cancelled the run."""
        if self.control is not None and self.control.cancelled:
            raise BackupCancelled("backup cancelled by the user")

    @property
    def local_snapshot_dir(self) -> Path:
        return self.config.snapshot_base / self.source.name

    @property
    def snapshot_name(self) -> str:
        return format_timestamp(self.timestamp)

    # ---- stages ----------------------------------------------------------

    def preflight(self) -> None:
        self._progress("preflight", f"checking {self.destination.describe()}")
        if not self.source.subvolume.exists():
            raise BtrfsError(f"source does not exist: {self.source.subvolume}")
        if not self.dry_run and not self.btrfs.is_subvolume(self.source.subvolume):
            raise BtrfsError(
                f"{self.source.subvolume} is not a btrfs subvolume"
            )
        for warning in self.destination.check_reachable():
            log.warning("[%s] %s", self.source.name, warning)
            self._progress("preflight", f"warning: {warning}")
        # Persist the policy on a remote destination before the first stream,
        # so the first backup honors the user's setup choice instead of a
        # remote default.  Here, not before the run: an unreachable
        # destination (or a changed host key) must fail this run and be
        # recorded, not escape the job manager.  A dry run changes nothing:
        # the request would really rewrite the destination's policy.
        if not self.dry_run:
            self.destination.set_retention(self.config.retention)
        self.destination.ensure_dirs(self.source.name)
        self.destination.clean_transfer_dir(self.source.name)

    def local_snapshots(self) -> list[Snapshot]:
        """Inventory local snapshots, annotating each with its identity UUID.

        A snapshot brought back from the destination has a new UUID of its own
        and carries the original one as ``received_uuid``, which is also the
        UUID ``btrfs send -p`` names as the parent.  The snapshot of this run
        keeps its own UUID: if it had inherited a ``received_uuid`` from the
        live subvolume, the stream would carry that one and the receiver must
        reject it, or two different snapshots would share one identity.
        """
        snapshots: list[Snapshot] = []
        for path in self.btrfs.list_snapshot_dirs(self.local_snapshot_dir):
            snapshot = Snapshot.from_path(self.source.name, path, location="local")
            if snapshot is None:
                continue
            try:
                info = self.btrfs.show(path)
            except Exception:  # noqa: BLE001 - a stray dir is not fatal
                log.debug("skipping unreadable local snapshot %s", path)
                continue
            snapshots.append(
                Snapshot(
                    source=snapshot.source,
                    name=snapshot.name,
                    created=snapshot.created,
                    path=snapshot.path,
                    uuid=(
                        info.uuid
                        if snapshot.name == self.snapshot_name
                        else info.identity_uuid()
                    ),
                    location="local",
                )
            )
        return snapshots

    def create_snapshot(self) -> Path:
        target = self.local_snapshot_dir / self.snapshot_name
        self._progress("snapshot", f"creating read-only snapshot {target}")
        self.btrfs.snapshot_readonly(self.source.subvolume, target)
        return target

    def choose_parent(
        self, local: list[Snapshot], remote: list[Snapshot]
    ) -> ParentMatch | None:
        if self.force_full:
            self._progress("parent", "full send forced by --full")
            return None
        match = resolve_parent(local, remote)
        if match is None:
            reason = explain_no_parent(local, remote)
            self._progress("parent", f"no incremental parent: {reason}")
            self._require_full_send_allowed(reason)
            return None
        self._progress(
            "parent",
            f"incremental parent {match.local.name} (uuid {match.uuid[:8]}…)",
        )
        return match

    def _require_full_send_allowed(self, reason: str) -> None:
        mode = self.config.behaviour.allow_full_send
        if self.force_full or mode == "always":
            return
        raise FullSendRequired(
            f"a full send is required for '{self.source.name}' because {reason}.\n"
            f"behaviour.allow_full_send is '{mode}'. Re-run with --full to "
            f"transfer the whole subvolume, or set allow_full_send = \"always\"."
        )

    def transfer(
        self,
        snapshot_path: Path,
        parent: ParentMatch | None,
        *,
        snapshot_uuid: str | None = None,
    ) -> None:
        temp_dir = self.destination.transfer_dir(self.source.name)
        parent_path = parent.local.path if parent else None
        send_argv = self.btrfs.send_argv(snapshot_path, parent_path)
        receiver_supports_zstd = getattr(self.destination, "can_compress", True)
        stages = build_pipeline(
            send_argv,
            lambda compressed: self.destination.receive_argv(temp_dir, compressed=compressed),
            compression=self.config.destination.compression,
            bandwidth_limit_kbps=self.config.destination.bandwidth_limit_kbps,
            remote=self.config.destination.is_remote,
            receiver_supports_zstd=receiver_supports_zstd,
            receive_prefix=(
                lambda compressed: self.destination.receive_preamble(
                    self.source.name,
                    self.snapshot_name,
                    snapshot_uuid,
                    compressed=compressed,
                )
                if self.config.destination.is_remote
                else None
            ),
        )
        if not receiver_supports_zstd and self.config.destination.compression != "none":
            self._progress(
                "transfer",
                "note: receiver does not support zstd compression; falling back to plain send",
            )
        strategy = "incremental" if parent else "full"
        self._progress("transfer", f"{strategy} send: {render_pipeline(stages)}")

        meter = self.write_meter
        last_disk = (time.monotonic(), meter.written() if meter else 0)
        counters = TransferCounters()
        # Only worth computing when someone shows it; a dry run sends nothing.
        estimate = (
            SendSizeEstimate(send_argv, self.btrfs.runner).start()
            if self.on_progress and not self.btrfs.runner.dry_run
            else None
        )

        def stream_total() -> str:
            if estimate is None:
                return ""
            if estimate.total is not None:
                return str(estimate.total)
            return ESTIMATING if estimate.pending else ""

        def tp_progress(bytes_sent: int, bps: float, elapsed: float) -> None:
            nonlocal last_disk
            self.bytes_sent = bytes_sent
            if not self.on_progress:
                return
            state = "paused" if self.control is not None and self.control.paused else strategy
            if meter is None:
                rate = _format_speed(bps)
            else:
                # The stream rate jumps between page-cache bursts and 0 while
                # a slow disk drains; the disk's own rate is what is happening.
                now, disk = time.monotonic(), meter.written()
                disk_bps = max(disk - last_disk[1], 0) / max(now - last_disk[0], 1e-6)
                last_disk = (now, disk)
                rate = f"writing {_format_speed(disk_bps)} to disk"
            msg = (
                f"{state}: {_format_bytes(bytes_sent)} sent, "
                f"{rate}, {_format_duration(elapsed)} elapsed"
            )
            self.on_progress(
                "transfer", msg, bytes_sent, bps, elapsed, counters.stream, stream_total()
            )

        try:
            result = run_pipeline(
                stages,
                self.btrfs.runner,
                on_progress=tp_progress if self.on_progress else None,
                control=self.control,
                counters=counters,
            )
        finally:
            if estimate is not None:
                estimate.cancel()
                if estimate.total is not None:
                    log.info(
                        "[%s] send stream: %d bytes, estimated %d",
                        self.source.name,
                        counters.stream,
                        estimate.total,
                    )
        if not result.ok:
            raise TransferError(result.describe())
        self._progress("transfer", "stream complete")

    def finalize(self) -> None:
        temp = self.destination.transfer_dir(self.source.name) / self.snapshot_name
        final = self.destination.source_dir(self.source.name) / self.snapshot_name
        self._progress("finalize", f"publishing {final}")
        self.destination.finalize(temp, final)

    def prune_remote(self, protected: set[str]) -> tuple[str, ...]:
        snapshots = self.destination.list_snapshots(self.source.name)
        plan = plan_retention(
            snapshots,
            self.config.retention,
            self.timestamp,
            protected=protected,
        )
        for snapshot in plan.delete:
            self._progress(
                "retention", f"pruning remote {snapshot.name} ({plan.reasons[snapshot.name]})"
            )
        if plan.delete:
            deleted = self.destination.prune_source(
                self.source.name,
                self.config.retention,
                self.timestamp,
                protected=protected,
            )
            for name in deleted:
                self.state.forget_snapshot(self.source.name, name, plan.delete[0].location)
            return deleted
        return ()

    def prune_local(self, protected: set[str]) -> tuple[str, ...]:
        snapshots = self.local_snapshots()
        plan = plan_local_retention(
            snapshots,
            self.config.local_retention.keep_snapshots,
            protected=protected,
        )
        for snapshot in plan.delete:
            self._progress("retention", f"pruning local {snapshot.name}")
            self.btrfs.delete(snapshot.path)
            self.state.forget_snapshot(self.source.name, snapshot.name, "local")
        return tuple(s.name for s in plan.delete)

    def rollback(self, snapshot_path: Path | None) -> None:
        """Undo a partial run so the next one starts from a clean state."""
        temp = self.destination.transfer_dir(self.source.name) / self.snapshot_name
        if self.config.destination.is_remote:
            try:
                self.destination.clean_transfer_dir(self.source.name)
                log.info("rolled back remote transfer leftovers for %s", self.source.name)
            except Exception:  # noqa: BLE001 - preserve the original failure
                log.debug("could not recover remote transfer %s", temp, exc_info=True)
        else:
            result = self.destination.exec(
                ["btrfs", "subvolume", "delete", str(temp)], check=False
            )
            if result.ok and not self.dry_run:
                log.info("rolled back remote transfer leftover %s", temp)
        if snapshot_path is not None and snapshot_path.exists():
            try:
                self.btrfs.delete(snapshot_path)
            except Exception:  # noqa: BLE001 - rollback must not mask the cause
                log.warning("could not remove local snapshot %s", snapshot_path)

    # ---- driver ----------------------------------------------------------

    def run(self) -> JobResult:
        # The timestamp names the snapshot and is shared by every source of a
        # run; the history records when this source really started.
        run_id = self.state.start_run(self.source.name, datetime.now())
        snapshot_path: Path | None = None
        strategy = "unknown"
        parent_name: str | None = None

        try:
            self._check_cancelled()
            self.preflight()

            remote_snapshots = self.destination.list_snapshots(self.source.name)
            self.state.sync_snapshots(
                self.source.name,
                "remote" if self.config.destination.is_remote else "destination",
                remote_snapshots,
            )

            self._check_cancelled()
            snapshot_path = self.create_snapshot()
            local_snapshots = self.local_snapshots()
            self.state.sync_snapshots(self.source.name, "local", local_snapshots)

            # The snapshot just created can never be a parent of itself.
            candidates = [s for s in local_snapshots if s.name != self.snapshot_name]
            parent = self.choose_parent(candidates, remote_snapshots)
            strategy = "incremental" if parent else "full"
            parent_name = parent.local.name if parent else None
            new_local = next(
                (snapshot for snapshot in local_snapshots if snapshot.name == self.snapshot_name),
                None,
            )
            snapshot_uuid = new_local.uuid if new_local else None

            self._check_cancelled()
            self.transfer(snapshot_path, parent, snapshot_uuid=snapshot_uuid)
            # No cancel point from here on: finalization must complete so the
            # received copy keeps its received_uuid (see finalize()).
            self.finalize()

            new_snapshot = Snapshot(
                source=self.source.name,
                name=self.snapshot_name,
                created=self.timestamp,
                path=self.destination.source_dir(self.source.name) / self.snapshot_name,
                uuid=None,
                location="remote" if self.config.destination.is_remote else "destination",
            )
            self.state.record_snapshot(new_snapshot)

            pruned_remote = self.prune_remote(protected={self.snapshot_name})
            pruned_local = self.prune_local(protected={self.snapshot_name})

            self.state.finish_run(
                run_id,
                status="success",
                finished=datetime.now(),
                bytes_sent=self.bytes_sent,
                strategy=strategy,
                parent_name=parent_name,
                snapshot=self.snapshot_name,
            )
            self._progress("done", f"{self.source.name} backed up ({strategy})")
            return JobResult(
                source=self.source.name,
                status="success",
                strategy=strategy,
                snapshot_name=self.snapshot_name,
                parent_name=parent_name,
                pruned_remote=pruned_remote,
                pruned_local=pruned_local,
            )

        except BackupCancelled as exc:
            self.rollback(snapshot_path)
            self.state.finish_run(
                run_id,
                status="cancelled",
                finished=datetime.now(),
                bytes_sent=self.bytes_sent,
                strategy=strategy,
                parent_name=parent_name,
                message=str(exc),
            )
            log.info("backup of %s cancelled", self.source.name)
            return JobResult(
                source=self.source.name,
                status="cancelled",
                strategy=strategy,
                parent_name=parent_name,
                message=str(exc),
            )

        except FullSendRequired as exc:
            self.rollback(snapshot_path)
            self.state.finish_run(
                run_id,
                status="needs-full-send",
                finished=datetime.now(),
                bytes_sent=self.bytes_sent,
                strategy=strategy,
                message=str(exc),
            )
            return JobResult(
                source=self.source.name,
                status="needs-full-send",
                strategy=strategy,
                message=str(exc),
            )

        except Exception as exc:  # noqa: BLE001 - reported, not swallowed
            self.rollback(snapshot_path)
            self.state.finish_run(
                run_id,
                status="failed",
                finished=datetime.now(),
                bytes_sent=self.bytes_sent,
                strategy=strategy,
                parent_name=parent_name,
                message=str(exc),
            )
            log.error("backup of %s failed: %s", self.source.name, exc)
            return JobResult(
                source=self.source.name,
                status="failed",
                strategy=strategy,
                parent_name=parent_name,
                message=str(exc),
            )
