"""Estimate the size of a btrfs send stream while the real send runs.

``btrfs send`` cannot say in advance how much it will send, which leaves the
progress display without a total.  Disk usage figures do not answer it
either: ``btrfs filesystem du`` counts what a subvolume references, not what
an incremental send transfers, and its shared/exclusive split depends on
every other snapshot of the filesystem.

``btrfs send --no-data`` with the same arguments walks exactly the same diff
as the real send -- the same parent, the same clone decisions -- but replaces
every ``write`` command by an ``update_extent`` command that only carries the
extent's length.  Summing those lengths and adding the size of the
metadata-only stream gives the size of the real stream to within the
per-write command overhead.  It reads metadata only, so it finishes well
before the real send on any non-trivial transfer, and it runs alongside it.

The stream is parsed here directly (the kernel's send stream format, stable
since protocol version 1) instead of through ``btrfs receive --dump``, so
there is one process less and no dependence on the dump's text format.

The estimate is advisory: any failure leaves the backup without a total but
never fails it.
"""

from __future__ import annotations

import logging
import struct
import threading
import time
from collections.abc import Sequence

from .runner import Runner

log = logging.getLogger(__name__)

#: ``struct btrfs_stream_header``: magic followed by a little-endian u32 version.
SEND_STREAM_MAGIC = b"btrfs-stream\0"
_STREAM_HEADER = struct.Struct("<13sI")
#: ``struct btrfs_cmd_header``: payload length, command, crc32c.
_CMD_HEADER = struct.Struct("<IHI")
#: ``struct btrfs_tlv_header``: attribute type and length.
_TLV_HEADER = struct.Struct("<HH")

#: ``BTRFS_SEND_C_UPDATE_EXTENT``: what ``--no-data`` sends instead of a write.
CMD_UPDATE_EXTENT = 22
#: ``BTRFS_SEND_A_SIZE``: the extent length (u64) of an update_extent.
ATTR_SIZE = 4

_READ_CHUNK = 1 << 20


class SendStreamSizer:
    """Incremental parser of a ``btrfs send --no-data`` stream.

    Feed it the stream in chunks of any size; :attr:`estimate` is the size
    the same send would have with file data.
    """

    def __init__(self) -> None:
        self._buffer = bytearray()
        self._header_seen = False
        #: Bytes of the metadata-only stream.
        self.stream_bytes = 0
        #: File data the real send transfers instead of the update_extents.
        self.data_bytes = 0

    @property
    def estimate(self) -> int:
        return self.stream_bytes + self.data_bytes

    def feed(self, chunk: bytes) -> None:
        self.stream_bytes += len(chunk)
        self._buffer += chunk
        pos = 0
        if not self._header_seen:
            if len(self._buffer) < _STREAM_HEADER.size:
                return
            magic, _version = _STREAM_HEADER.unpack_from(self._buffer)
            if magic != SEND_STREAM_MAGIC:
                raise ValueError("not a btrfs send stream")
            self._header_seen = True
            pos = _STREAM_HEADER.size
        while len(self._buffer) - pos >= _CMD_HEADER.size:
            length, cmd, _crc = _CMD_HEADER.unpack_from(self._buffer, pos)
            end = pos + _CMD_HEADER.size + length
            if end > len(self._buffer):
                break
            if cmd == CMD_UPDATE_EXTENT:
                self.data_bytes += _attr_u64(self._buffer, pos + _CMD_HEADER.size, end, ATTR_SIZE)
            pos = end
        del self._buffer[:pos]


def _attr_u64(buffer: bytearray, start: int, end: int, wanted: int) -> int:
    """The u64 attribute ``wanted`` of a command payload, 0 when absent."""
    pos = start
    while pos + _TLV_HEADER.size <= end:
        kind, length = _TLV_HEADER.unpack_from(buffer, pos)
        pos += _TLV_HEADER.size
        if kind == wanted and length == 8 and pos + 8 <= end:
            return struct.unpack_from("<Q", buffer, pos)[0]
        pos += length
    return 0


def no_data_argv(send_argv: Sequence[str]) -> list[str]:
    """The send argv with ``--no-data``, so the estimate uses the same parent."""
    if list(send_argv[:2]) != ["btrfs", "send"]:
        raise ValueError(f"not a btrfs send command: {list(send_argv)}")
    return ["btrfs", "send", "--no-data", *send_argv[2:]]


class SendSizeEstimate:
    """Runs ``btrfs send --no-data`` in a background thread.

    :attr:`total` is None until the estimate is known; :attr:`pending` is
    True while it is still being computed.  :meth:`cancel` stops it, e.g.
    when the real transfer has ended first.
    """

    #: Seconds :meth:`cancel` waits after SIGTERM before it kills the send.
    TERMINATE_GRACE_SECONDS = 5.0

    def __init__(self, send_argv: Sequence[str], runner: Runner) -> None:
        self.argv = no_data_argv(send_argv)
        self.runner = runner
        self.total: int | None = None
        self.pending = False
        self._cancel = threading.Event()
        self._lock = threading.Lock()
        self._proc = None
        self._thread: threading.Thread | None = None

    def start(self) -> SendSizeEstimate:
        self.pending = True
        self._thread = threading.Thread(target=self._run, daemon=True, name="send-size-estimate")
        self._thread.start()
        return self

    def cancel(self) -> None:
        """Stop the estimate and return only once its ``btrfs send`` is gone.

        The kernel refuses to delete a subvolume while a send runs on it, as
        the snapshot or as the ``-p`` parent.  Rollback and retention delete
        exactly those right after the transfer, so a send still walking the
        metadata would make them fail.
        """
        self._cancel.set()
        with self._lock:
            proc = self._proc
        if proc is not None:
            _signal(proc, "terminate")
        thread = self._thread
        if thread is None:
            return
        # The worker thread reaps the process; only it calls wait().
        thread.join(self.TERMINATE_GRACE_SECONDS)
        if thread.is_alive() and proc is not None:
            log.warning("send size estimate ignored SIGTERM; killing it")
            _signal(proc, "kill")
            thread.join(self.TERMINATE_GRACE_SECONDS)

    def _run(self) -> None:
        try:
            self.total = self._measure()
        except Exception as exc:  # noqa: BLE001 - the estimate must never fail a backup
            log.warning("could not estimate the send size: %s", exc)
        finally:
            self.pending = False

    def _measure(self) -> int | None:
        started = time.perf_counter()
        if self._cancel.is_set():
            return None
        proc = self.runner.popen(self.argv)
        with self._lock:
            self._proc = proc
            # cancel() may have run between the check above and here.
            if self._cancel.is_set():
                _signal(proc, "terminate")
        sizer = SendStreamSizer()
        try:
            assert proc.stdout is not None
            while chunk := proc.stdout.read1(_READ_CHUNK):
                sizer.feed(chunk)
        finally:
            proc.stdout.close()
            stderr = proc.stderr.read() if proc.stderr is not None else b""
            returncode = proc.wait()
        if self._cancel.is_set():
            log.debug("send size estimate cancelled")
            return None
        if returncode != 0:
            detail = stderr.decode("utf-8", "replace").strip()
            raise RuntimeError(f"btrfs send --no-data exited {returncode}: {detail}")
        log.info(
            "send size estimate: %d bytes (%d of file data) in %.1f s",
            sizer.estimate,
            sizer.data_bytes,
            time.perf_counter() - started,
        )
        return sizer.estimate


def _signal(proc, action: str) -> None:
    if proc.poll() is None:
        try:
            getattr(proc, action)()
        except OSError:  # pragma: no cover - already gone
            pass
