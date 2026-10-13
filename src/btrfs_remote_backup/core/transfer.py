"""The send | receive pipeline.

Both ends' exit codes are checked explicitly.  The shell script relied on
``set -o pipefail`` plus a single ``$?`` read, which conflates a failing sender
with a failing receiver and makes diagnostics poor.
"""

from __future__ import annotations

import logging
import os
import select
import shlex
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TypeAlias

from ..errors import BackupCancelled, TransferError
from .runner import Runner

log = logging.getLogger(__name__)

# Callable that returns the receive argv: receive_argv(compressed: bool) -> list[str]
ReceiveArgvFn = Callable[[bool], list[str]]
ReceivePrefixFn: TypeAlias = Callable[[bool], str | None]

# Progress callback: progress(bytes_sent, bytes_per_sec, elapsed_sec)
ProgressFn = Callable[[int, float, float], None]


@dataclass
class TransferCounters:
    """Byte counters of a running pipeline, read by another thread.

    ``wire`` is what reaches the receiver stage (after compression, rate
    limiting and the protocol header): the figure behind "sent" and "MB/s".
    ``stream`` is what ``btrfs send`` has produced so far, in the same unit
    as a send size estimate, so it is what the share done and the remaining
    time are computed from.  Without stages in between both are equal.
    """

    wire: int = 0
    stream: int = 0

# Sampling window for the 60-second speed chart kept by callers.
SPEED_HISTORY_SECONDS = 60
SPEED_SAMPLE_INTERVAL = 1.0  # seconds between speed samples


@dataclass
class TransferResult:
    send_returncode: int
    receive_returncode: int
    send_stderr: str
    receive_stderr: str

    @property
    def ok(self) -> bool:
        return self.send_returncode == 0 and self.receive_returncode == 0

    def describe(self) -> str:
        """One failure message, the failing stage first, keeping both apart.

        A receiver that dies makes the sender fail with SIGPIPE: the receive
        error is the cause and goes first.  A sender that fails on its own
        (an error, or killed) leaves the receiver with a truncated stream
        ("short read from stream"): then the send error is the cause.
        Status summaries show only the first part, so the order decides
        which stage the user is told about.  btrfs prints its ``At subvol …``
        progress line before the real ``ERROR:`` line; that noise is dropped.
        """
        receive = (
            f"btrfs receive exited {self.receive_returncode}: "
            f"{_error_lines(self.receive_stderr)}"
        )
        send = f"btrfs send exited {self.send_returncode}: {_error_lines(self.send_stderr)}"
        if self.send_returncode == 0:
            return receive if self.receive_returncode != 0 else ""
        if self.receive_returncode == 0:
            return send
        if self.send_returncode == -signal.SIGPIPE:
            return f"{receive}; btrfs send stopped because the receiver exited"
        return f"{send}; {receive}"


def _error_lines(stderr: str) -> str:
    lines = [
        line.strip()
        for line in stderr.splitlines()
        if line.strip() and not line.startswith(("At subvol ", "At snapshot "))
    ]
    return " ".join(lines) or stderr.strip()


def build_pipeline(
    send_argv: list[str],
    receive_argv: list[str] | ReceiveArgvFn,
    *,
    compression: str = "auto",
    bandwidth_limit_kbps: int = 0,
    remote: bool = True,
    receiver_supports_zstd: bool = True,
    receive_prefix: ReceivePrefixFn | str | None = None,
) -> list[list[str]]:
    """Build the list of pipeline stages between sender and receiver.

    Compression only pays off across a network link, so ``auto`` enables zstd
    for remote destinations and skips it for locally attached disks.  Stages
    whose tools are not installed are silently dropped.

    ``receive_argv`` can be either a plain argv list (used when compression is
    off, and kept for backward compatibility) or a callable ``fn(compressed)``
    that returns the appropriate receiver argv.  The callable form is required
    when compression may be enabled, because different backends (local disk,
    SSH+sudo, SSH+restricted-helper) need different decompression strategies
    and only the backend knows how to produce a safe argv for its target.

    ``receiver_supports_zstd=False`` forces compression off even when the
    config asks for it -- used when the destination's helper predates the
    ``receive-zstd`` verb so we can fall back to plain btrfs receive instead
    of failing with "unsupported verb".
    """
    stages: list[list[str]] = [list(send_argv)]

    want_compression = (
        receiver_supports_zstd
        and (compression == "zstd" or (compression == "auto" and remote))
    )
    use_compression = want_compression and bool(shutil.which("zstd"))

    if use_compression:
        stages.append(["zstd", "-3", "-T0", "-c"])

    if bandwidth_limit_kbps > 0 and shutil.which("pv"):
        stages.append(["pv", "-q", "-L", f"{bandwidth_limit_kbps}k"])

    if receive_prefix is not None:
        header = (
            receive_prefix(use_compression)
            if callable(receive_prefix)
            else receive_prefix
        )
        if header:
            from .protocol import prefix_argv

            # The protocol header is written after compression/rate limiting
            # and immediately before the forced SSH receiver.  No shell
            # pipeline is needed to frame a binary btrfs-send stream.
            stages.append(prefix_argv(header))

    if callable(receive_argv):
        stages.append(list(receive_argv(use_compression)))
    else:
        if use_compression:
            # Legacy path: wrap a plain argv list locally. Works for local
            # receivers and other non-protocol callers.
            stages.append(_legacy_decompress_wrapper(receive_argv))
        else:
            stages.append(list(receive_argv))
    return stages


def _legacy_decompress_wrapper(receive_argv: list[str]) -> list[str]:
    """Prefix a plain argv list with zstd decompression.

    Kept for callers that pass a bare argv list (restore/bootstrap). For an
    SSH receiver the decompression is injected into the remote command
    string; for a local receiver we wrap the pipeline in ``sh -c``.
    """
    if receive_argv and receive_argv[0] == "ssh":
        *ssh_part, remote_cmd = receive_argv
        return [*ssh_part, f"zstd -d -c | {remote_cmd}"]
    return ["sh", "-c", f"zstd -d -c | {shlex.join(receive_argv)}"]


def render_pipeline(stages: list[list[str]]) -> str:
    return " | ".join(shlex.join(stage) for stage in stages)


@dataclass
class TransferControl:
    """Lets another thread cancel or pause a running pipeline.

    Pausing stops forwarding bytes between the producers and the receiver.
    Back-pressure then stalls ``btrfs send`` while every process stays alive,
    and the SSH connection is kept open by its own keep-alives, so the
    transfer continues exactly where it stopped.
    """

    cancel: threading.Event = field(default_factory=threading.Event)
    pause: threading.Event = field(default_factory=threading.Event)

    @property
    def cancelled(self) -> bool:
        return self.cancel.is_set()

    @property
    def paused(self) -> bool:
        return self.pause.is_set()


# How long processes get to exit after SIGTERM before they are killed.
TERMINATE_GRACE_SECONDS = 5.0
_POLL_SECONDS = 0.2


def run_pipeline(
    stages: list[list[str]],
    runner: Runner,
    *,
    on_progress: ProgressFn | None = None,
    control: TransferControl | None = None,
    counters: TransferCounters | None = None,
) -> TransferResult:
    """Execute the pipeline, reporting each end's exit status separately.

    When ``on_progress`` is supplied it is called once per
    :data:`SPEED_SAMPLE_INTERVAL` during the transfer with ``(bytes_sent,
    bytes_per_sec, elapsed_sec)``, also while the stream is stalled or paused
    (speed 0).  Bytes are counted on the wire between the last producer stage
    and the receiver, which for SSH backups is exactly what travels over the
    network -- the figure the user cares about when watching "MB/s".

    ``control`` cancels (raises :class:`BackupCancelled` after terminating
    every stage) or pauses the transfer from another thread.  ``counters``
    exposes the wire and send-stream byte counts while the pipeline runs.
    """
    rendered = render_pipeline(stages)
    if runner.dry_run:
        log.info("[dry-run] %s", rendered)
        return TransferResult(0, 0, "", "")

    log.debug("pipeline: %s", rendered)

    # Split into producers (everything except the last stage) and receiver.
    if len(stages) < 2:
        # Degenerate case: single stage, just run it.
        return _run_single(stages[0], runner)

    producer_stages = stages[:-1]
    receiver_stage = stages[-1]

    if on_progress is None and control is None:
        return _run_naive_pipeline(stages)

    # With progress or control: interpose a byte-counter thread between the
    # last producer and the receiver.  It is also where pausing happens.
    return _run_pipeline_with_progress(
        producer_stages,
        receiver_stage,
        on_progress or (lambda _n, _bps, _t: None),
        control or TransferControl(),
        counters or TransferCounters(),
    )


def _run_single(stage: list[str], runner: Runner) -> TransferResult:
    proc = subprocess.Popen(  # noqa: S603
        stage, stdout=None, stderr=subprocess.PIPE
    )
    _, stderr = proc.communicate()
    return TransferResult(
        send_returncode=proc.returncode,
        receive_returncode=proc.returncode,
        send_stderr=stderr.decode("utf-8", "replace").strip(),
        receive_stderr=stderr.decode("utf-8", "replace").strip(),
    )


def _run_naive_pipeline(stages: list[list[str]]) -> TransferResult:
    """Original pipeline runner: chains producers directly to receiver."""
    processes: list[subprocess.Popen[bytes]] = []
    stderr_buffers: dict[int, bytes] = {}
    threads: list[threading.Thread] = []

    try:
        previous_stdout = None
        for index, stage in enumerate(stages):
            is_last = index == len(stages) - 1
            proc = subprocess.Popen(  # noqa: S603 - argv lists only
                stage,
                stdin=previous_stdout,
                stdout=None if is_last else subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            if previous_stdout is not None:
                previous_stdout.close()
            previous_stdout = proc.stdout
            processes.append(proc)

            def drain(p: subprocess.Popen[bytes], key: int) -> None:
                assert p.stderr is not None
                stderr_buffers[key] = p.stderr.read()

            thread = threading.Thread(target=drain, args=(proc, index), daemon=True)
            thread.start()
            threads.append(thread)

        for proc in processes:
            proc.wait()
        for thread in threads:
            thread.join(timeout=5)
    except FileNotFoundError as exc:
        raise TransferError(f"pipeline component missing: {exc}") from exc
    finally:
        for proc in processes:
            if proc.poll() is None:  # pragma: no cover - defensive
                proc.terminate()

    def stderr_of(index: int) -> str:
        return stderr_buffers.get(index, b"").decode("utf-8", "replace").strip()

    return TransferResult(
        send_returncode=processes[0].returncode,
        receive_returncode=processes[-1].returncode,
        send_stderr=stderr_of(0),
        receive_stderr=stderr_of(len(processes) - 1),
    )


def _terminate_all(processes: list[subprocess.Popen[bytes]]) -> None:
    """SIGTERM every stage, then SIGKILL whatever is still alive."""
    for proc in processes:
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:  # pragma: no cover - already gone
                pass
    deadline = time.monotonic() + TERMINATE_GRACE_SECONDS
    for proc in processes:
        try:
            proc.wait(timeout=max(deadline - time.monotonic(), 0.01))
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def _wait_all(
    processes: list[subprocess.Popen[bytes]], control: TransferControl
) -> bool:
    """Wait for every stage; terminate them all on cancel.  True if cancelled."""
    while any(proc.poll() is None for proc in processes):
        if control.cancel.wait(_POLL_SECONDS):
            log.info("transfer cancelled; terminating the pipeline")
            _terminate_all(processes)
            return True
    return False


def _run_pipeline_with_progress(
    producer_stages: list[list[str]],
    receiver_stage: list[str],
    on_progress: ProgressFn,
    control: TransferControl,
    counters: TransferCounters,
) -> TransferResult:
    """Run the pipeline with a byte-counter thread between producers and receiver.

    With stages between ``btrfs send`` and the receiver (compression, rate
    limit, protocol header) a second counting copier sits right behind the
    sender, so the raw stream size is known as well as the wire size.
    """
    # Create two pipes: producer -> counter, counter -> receiver.
    prod_read, prod_write = os.pipe()
    recv_read, recv_write = os.pipe()

    processes: list[subprocess.Popen[bytes]] = []
    stderr_buffers: dict[int, bytes] = {}
    threads: list[threading.Thread] = []
    tap_stream = len(producer_stages) > 1
    counter = _ByteCounter(control, on_progress, counters, count_stream=not tap_stream)
    cancelled = False

    try:
        # Start producer chain.
        previous_stdout_fd = None
        for index, stage in enumerate(producer_stages):
            is_last_producer = index == len(producer_stages) - 1
            tap = tap_stream and index == 0
            if tap:
                tap_read, stdout_fd = os.pipe()
            else:
                stdout_fd = prod_write if is_last_producer else subprocess.PIPE
            pass_fds_list = [prod_write] if stdout_fd == prod_write else []
            try:
                proc = subprocess.Popen(  # noqa: S603
                    stage,
                    stdin=previous_stdout_fd,
                    stdout=stdout_fd,
                    stderr=subprocess.PIPE,
                    pass_fds=pass_fds_list,
                )
            except OSError:
                if tap:
                    os.close(tap_read)
                    os.close(stdout_fd)
                raise
            if previous_stdout_fd is not None:
                os.close(previous_stdout_fd)
                previous_stdout_fd = None
            if tap:
                # btrfs send -> stream counter -> next stage.
                os.close(stdout_fd)
                previous_stdout_fd, tap_write = os.pipe()
                _start_stream_tap(tap_read, tap_write, counters)
            elif stdout_fd == subprocess.PIPE:
                previous_stdout_fd = proc.stdout.fileno() if proc.stdout else None
            else:
                # Last producer owns prod_write; close our copy.
                os.close(prod_write)
                prod_write = -1
            processes.append(proc)
            key = index

            def drain(p: subprocess.Popen[bytes], k: int = key) -> None:
                assert p.stderr is not None
                stderr_buffers[k] = p.stderr.read()

            thread = threading.Thread(target=drain, args=(proc,), daemon=True)
            thread.start()
            threads.append(thread)

        recv_index = len(processes)
        recv_proc = subprocess.Popen(  # noqa: S603
            receiver_stage,
            stdin=recv_read,
            stdout=None,
            stderr=subprocess.PIPE,
            pass_fds=[recv_read],
        )
        os.close(recv_read)
        recv_read = -1
        processes.append(recv_proc)

        def drain_recv(p: subprocess.Popen[bytes] = recv_proc) -> None:
            assert p.stderr is not None
            stderr_buffers[recv_index] = p.stderr.read()

        thread = threading.Thread(target=drain_recv, daemon=True)
        thread.start()
        threads.append(thread)

        # Start the byte counter.
        counter.start(prod_read, recv_write)
        prod_read = recv_write = -1  # ownership transferred to the counter thread

        cancelled = _wait_all(processes, control)
        counter.done.wait(timeout=5)
        for thread in threads:
            thread.join(timeout=5)
    except FileNotFoundError as exc:
        raise TransferError(f"pipeline component missing: {exc}") from exc
    finally:
        counter.stop()
        for fd in (prod_read, prod_write, recv_read, recv_write):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        for proc in processes:
            if proc.poll() is None:  # pragma: no cover - defensive
                proc.terminate()

    if cancelled:
        raise BackupCancelled("transfer cancelled by the user")

    def stderr_of(index: int) -> str:
        return stderr_buffers.get(index, b"").decode("utf-8", "replace").strip()

    return TransferResult(
        send_returncode=processes[0].returncode,
        receive_returncode=processes[-1].returncode,
        send_stderr=stderr_of(0),
        receive_stderr=stderr_of(recv_index),
    )


class _ByteCounter:
    """Copies producer output to the receiver, counting and gating bytes.

    Two threads: the copier moves data (and holds it back while paused), and
    a ticker reports progress once per :data:`SPEED_SAMPLE_INTERVAL`.  The
    ticker never touches the pipes, so a copier blocked in ``write()`` -- a
    stalled network or receiver -- still produces regular reports with speed
    0 instead of falling silent.
    """

    CHUNK = 65536

    def __init__(
        self,
        control: TransferControl,
        on_progress: ProgressFn,
        counters: TransferCounters | None = None,
        *,
        count_stream: bool = True,
    ) -> None:
        self.control = control
        self.on_progress = on_progress
        self.counters = counters or TransferCounters()
        self.count_stream = count_stream
        self.total = 0
        self.done = threading.Event()
        self._stop = threading.Event()
        self._start = time.monotonic()

    def start(self, read_fd: int, write_fd: int) -> None:
        self._start = time.monotonic()
        threading.Thread(
            target=self._copy, args=(read_fd, write_fd), daemon=True, name="byte-counter"
        ).start()
        threading.Thread(target=self._tick, daemon=True, name="progress-ticker").start()

    def stop(self) -> None:
        self.done.set()
        self._stop.set()

    def _copy(self, read_fd: int, write_fd: int) -> None:
        try:
            while not self.control.cancelled:
                if self.control.paused:
                    # Hold the data back; back-pressure pauses btrfs send.
                    self.control.cancel.wait(_POLL_SECONDS)
                    continue
                ready, _, _ = select.select([read_fd], [], [], _POLL_SECONDS)
                if not ready:
                    continue
                chunk = os.read(read_fd, self.CHUNK)
                if not chunk:
                    break  # EOF from the producer
                view = memoryview(chunk)
                while view:
                    written = os.write(write_fd, view)
                    view = view[written:]
                    self.total += written
                    self.counters.wire = self.total
                    if self.count_stream:
                        self.counters.stream = self.total
        except OSError as exc:
            log.debug("byte-counter I/O ended: %s", exc)
        finally:
            for fd in (read_fd, write_fd):
                try:
                    os.close(fd)
                except OSError:
                    pass
            self.done.set()

    def _tick(self) -> None:
        last_bytes = 0
        last_time = self._start
        while True:
            finished = self.done.wait(SPEED_SAMPLE_INTERVAL) or self._stop.is_set()
            now = time.monotonic()
            total = self.total
            speed = 0.0 if finished else max(total - last_bytes, 0) / max(now - last_time, 1e-6)
            try:
                self.on_progress(total, speed, now - self._start)
            except Exception:  # noqa: BLE001
                log.exception("progress callback raised")
            if finished:
                return
            last_bytes, last_time = total, now


def _start_stream_tap(read_fd: int, write_fd: int, counters: TransferCounters) -> None:
    """Copy ``btrfs send``'s output to the next stage, counting it.

    No pausing or cancel checks here: pausing holds back the wire counter
    downstream, whose back-pressure stalls this copy too, and cancelling
    terminates the processes on both sides, which ends it with EOF or EPIPE.
    """

    def copy() -> None:
        try:
            while chunk := os.read(read_fd, _ByteCounter.CHUNK):
                view = memoryview(chunk)
                while view:
                    written = os.write(write_fd, view)
                    view = view[written:]
                    counters.stream += written
        except OSError as exc:
            log.debug("stream counter I/O ended: %s", exc)
        finally:
            for fd in (read_fd, write_fd):
                try:
                    os.close(fd)
                except OSError:
                    pass

    threading.Thread(target=copy, daemon=True, name="stream-counter").start()


# ---- formatting helpers for progress display -----------------------------


def format_bytes(n: int) -> str:
    """Human-readable byte count (B / KB / MB / GB / TB)."""
    value = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(value) < 1024 or unit == "TB":
            precision = 0 if unit == "B" or value >= 100 else 1
            return f"{value:.{precision}f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"  # pragma: no cover


def format_speed(bps: float) -> str:
    """Human-readable speed in MB/s (or KB/s, GB/s as appropriate)."""
    value = float(bps)
    if value < 1024:
        return f"{value:.0f} B/s"
    value /= 1024
    if value < 1024:
        return f"{value:.1f} KB/s"
    value /= 1024
    if value < 1024:
        return f"{value:.1f} MB/s"
    value /= 1024
    return f"{value:.2f} GB/s"


def format_duration(seconds: float) -> str:
    """HH:MM:SS or MM:SS duration."""
    seconds = int(max(seconds, 0))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:d}:{m:02d}:{s:02d}"
    return f"{m:d}:{s:02d}"


def format_run_figures(bytes_sent: int | None, duration: float | None) -> tuple[str, str]:
    """``(size, duration)`` history columns of one run; ``—`` where unknown."""
    size = format_bytes(bytes_sent) if bytes_sent is not None else "—"
    took = format_duration(duration) if duration is not None else "—"
    return size, took
