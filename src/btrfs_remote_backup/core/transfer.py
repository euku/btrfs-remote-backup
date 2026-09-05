"""The send | receive pipeline.

Both ends' exit codes are checked explicitly.  The shell script relied on
``set -o pipefail`` plus a single ``$?`` read, which conflates a failing sender
with a failing receiver and makes diagnostics poor.
"""

from __future__ import annotations

import logging
import shlex
import shutil
import subprocess
import threading
from dataclasses import dataclass

from ..errors import TransferError
from .runner import Runner

log = logging.getLogger(__name__)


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
    receive_argv: list[str],
    *,
    compression: str = "auto",
    bandwidth_limit_kbps: int = 0,
    remote: bool = True,
) -> list[list[str]]:
    """Build the list of pipeline stages between sender and receiver.

    Compression only pays off across a network link, so ``auto`` enables zstd
    for remote destinations and skips it for locally attached disks.  Stages
    whose tools are not installed are silently dropped.
    """
    stages: list[list[str]] = [list(send_argv)]

    want_compression = compression == "zstd" or (compression == "auto" and remote)
    if want_compression and shutil.which("zstd"):
        stages.append(["zstd", "-3", "-T0", "-c"])
        receive_argv = _decompress_wrapper(receive_argv)

    if bandwidth_limit_kbps > 0 and shutil.which("pv"):
        stages.append(["pv", "-q", "-L", f"{bandwidth_limit_kbps}k"])

    stages.append(list(receive_argv))
    return stages


def _decompress_wrapper(receive_argv: list[str]) -> list[str]:
    """Prefix the receiving side with a zstd decompressor.

    For an SSH receiver the decompression must happen on the far end, so it is
    injected into the remote command string; for a local receiver we simply add
    another local stage-equivalent via ``sh -c``.
    """
    if receive_argv and receive_argv[0] == "ssh":
        *ssh_part, remote_cmd = receive_argv
        return [*ssh_part, f"zstd -d -c | {remote_cmd}"]
    return ["sh", "-c", f"zstd -d -c | {shlex.join(receive_argv)}"]


def render_pipeline(stages: list[list[str]]) -> str:
    return " | ".join(shlex.join(stage) for stage in stages)


def run_pipeline(stages: list[list[str]], runner: Runner) -> TransferResult:
    """Execute the pipeline, reporting each end's exit status separately."""
    rendered = render_pipeline(stages)
    if runner.dry_run:
        log.info("[dry-run] %s", rendered)
        return TransferResult(0, 0, "", "")

    log.debug("pipeline: %s", rendered)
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
