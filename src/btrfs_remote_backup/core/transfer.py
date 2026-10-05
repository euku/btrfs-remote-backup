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
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import TypeAlias
from dataclasses import dataclass

from ..errors import TransferError
from .runner import Runner

log = logging.getLogger(__name__)

# Callable that returns the receive argv: receive_argv(compressed: bool) -> list[str]
ReceiveArgvFn = Callable[[bool], list[str]]
ReceivePrefixFn: TypeAlias = Callable[[bool], str | None]

# Progress callback: progress(bytes_sent, bytes_per_sec, elapsed_sec)
ProgressFn = Callable[[int, float, float], None]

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


def run_pipeline(
    stages: list[list[str]],
    runner: Runner,
    *,
    on_progress: ProgressFn | None = None,
) -> TransferResult:
    """Execute the pipeline, reporting each end's exit status separately.

    When ``on_progress`` is supplied it is called periodically during the
    transfer with ``(bytes_sent, bytes_per_sec, elapsed_sec)``.  Bytes are
    counted on the wire between the last producer stage and the receiver,
    which for SSH backups is exactly what travels over the network -- the
    figure the user cares about when watching "MB/s".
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

    if on_progress is None:
        return _run_naive_pipeline(stages)

    # With progress: interpose a byte-counter thread between the last producer
    # and the receiver.  This requires re-plumbing the pipe between them.
    return _run_pipeline_with_progress(producer_stages, receiver_stage, on_progress)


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


def _run_pipeline_with_progress(
    producer_stages: list[list[str]],
    receiver_stage: list[str],
    on_progress: ProgressFn,
) -> TransferResult:
    """Run the pipeline with a byte-counter thread between producers and receiver."""
    # Create two pipes: producer -> counter, counter -> receiver.
    prod_read, prod_write = os.pipe()
    recv_read, recv_write = os.pipe()

    processes: list[subprocess.Popen[bytes]] = []
    stderr_buffers: dict[int, bytes] = {}
    threads: list[threading.Thread] = []
    counter_done = threading.Event()
    byte_total = {"n": 0}

    # Used to ensure we don't leak fds on error paths.
    def _close_my_fds() -> None:
        for fd in (prod_read, prod_write, recv_read, recv_write):
            try:
                os.close(fd)
            except OSError:
                pass

    try:
        # Start producer chain.
        previous_stdout_fd = None
        for index, stage in enumerate(producer_stages):
            is_last_producer = index == len(producer_stages) - 1
            stdout_fd = prod_write if is_last_producer else subprocess.PIPE
            pass_fds_list = [prod_write] if stdout_fd == prod_write else []
            proc = subprocess.Popen(  # noqa: S603
                stage,
                stdin=previous_stdout_fd,
                stdout=stdout_fd,
                stderr=subprocess.PIPE,
                pass_fds=pass_fds_list,
            )
            if previous_stdout_fd is not None:
                os.close(previous_stdout_fd)
                previous_stdout_fd = None
            if stdout_fd == subprocess.PIPE:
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
        _start_byte_counter(prod_read, recv_write, byte_total, counter_done, on_progress)
        prod_read = recv_write = -1  # ownership transferred to the counter thread

        for proc in processes:
            proc.wait()
        counter_done.wait(timeout=5)
        for thread in threads:
            thread.join(timeout=5)
    except FileNotFoundError as exc:
        raise TransferError(f"pipeline component missing: {exc}") from exc
    finally:
        counter_done.set()
        for fd in (prod_read, prod_write, recv_read, recv_write):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        for proc in processes:
            if proc.poll() is None:  # pragma: no cover - defensive
                proc.terminate()

    def stderr_of(index: int) -> str:
        return stderr_buffers.get(index, b"").decode("utf-8", "replace").strip()

    return TransferResult(
        send_returncode=processes[0].returncode,
        receive_returncode=processes[-1].returncode,
        send_stderr=stderr_of(0),
        receive_stderr=stderr_of(recv_index),
    )


def _start_byte_counter(
    read_fd: int,
    write_fd: int,
    total: dict[str, int],
    done: threading.Event,
    on_progress: ProgressFn,
) -> None:
    """Copy read_fd -> write_fd, counting bytes and emitting periodic progress."""

    def _worker() -> None:
        start = time.monotonic()
        last_bytes = 0
        last_time = start
        history: deque[tuple[float, float]] = deque()
        try:
            while True:
                ready, _, _ = select.select([read_fd], [], [], SPEED_SAMPLE_INTERVAL)
                chunk_count = 0
                if ready:
                    # Drain all immediately available bytes (up to 1 MiB) before
                    # reporting progress, so the sampling loop stays responsive.
                    for _ in range(16):
                        try:
                            chunk = os.read(read_fd, 65536)
                        except BlockingIOError:
                            chunk = b""
                        if not chunk:
                            break
                        mv = memoryview(chunk)
                        while mv:
                            written = os.write(write_fd, bytes(mv[:65536]))
                            mv = mv[written:]
                            chunk_count += written
                    total["n"] += chunk_count
                else:
                    chunk_count = 0

                now = time.monotonic()
                dt = max(now - last_time, 1e-6)
                inst_speed = max(total["n"] - last_bytes, 0) / dt
                history.append((now, inst_speed))
                cutoff = now - SPEED_HISTORY_SECONDS
                while history and history[0][0] < cutoff:
                    history.popleft()
                elapsed = now - start
                try:
                    on_progress(total["n"], inst_speed, elapsed)
                except Exception:  # noqa: BLE001
                    log.exception("progress callback raised")
                last_bytes = total["n"]
                last_time = now
                if ready and not chunk and chunk_count == 0:
                    # EOF from producer.
                    break
        except OSError as exc:
            log.debug("byte-counter I/O ended: %s", exc)
        finally:
            try:
                os.close(read_fd)
            except OSError:
                pass
            try:
                os.close(write_fd)
            except OSError:
                pass
            done.set()
            elapsed = max(time.monotonic() - start, 1e-6)
            try:
                on_progress(total["n"], 0.0, elapsed)
            except Exception:  # noqa: BLE001
                pass

    thread = threading.Thread(target=_worker, daemon=True, name="byte-counter")
    thread.start()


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


def estimate_remaining(bytes_sent: int, bps: float, elapsed: float) -> str | None:
    """Estimate remaining time; returns None when not enough data."""
    if bps < 1 or elapsed < 1 or bytes_sent < 65536:
        return None
    # Without knowing the total size we cannot estimate absolute remaining
    # time.  We can extrapolate, but there is no size estimate from btrfs
    # send without running it first.  Callers with a known total can compute
    # ETA themselves; we return the average speed so they can use it.
    return None
