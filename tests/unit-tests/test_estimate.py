"""Send size estimate from ``btrfs send --no-data`` (core/estimate.py)."""

from __future__ import annotations

import struct
import sys
import time
import zlib

import pytest

from btrfs_remote_backup.core.estimate import (
    ATTR_SIZE,
    CMD_UPDATE_EXTENT,
    SEND_STREAM_MAGIC,
    SendSizeEstimate,
    SendStreamSizer,
    no_data_argv,
)
from btrfs_remote_backup.core.runner import Runner

# Command and attribute numbers of the kernel's send stream (send.h).
CMD_SUBVOL, CMD_MKFILE, CMD_CLONE, CMD_END = 1, 3, 16, 21
ATTR_UUID, ATTR_PATH, ATTR_FILE_OFFSET = 1, 15, 18


def tlv(kind: int, value: bytes) -> bytes:
    return struct.pack("<HH", kind, len(value)) + value


def command(cmd: int, *attrs: bytes) -> bytes:
    payload = b"".join(attrs)
    # The parser ignores the crc; a real one keeps the fixture honest.
    return struct.pack("<IHI", len(payload), cmd, zlib.crc32(payload)) + payload


def update_extent(path: bytes, offset: int, size: int) -> bytes:
    return command(
        CMD_UPDATE_EXTENT,
        tlv(ATTR_PATH, path),
        tlv(ATTR_FILE_OFFSET, struct.pack("<Q", offset)),
        tlv(ATTR_SIZE, struct.pack("<Q", size)),
    )


def stream(*commands: bytes, version: int = 1) -> bytes:
    return SEND_STREAM_MAGIC + struct.pack("<I", version) + b"".join(commands)


NO_DATA_STREAM = stream(
    command(CMD_SUBVOL, tlv(ATTR_PATH, b"home"), tlv(ATTR_UUID, b"u" * 16)),
    command(CMD_MKFILE, tlv(ATTR_PATH, b"o257-1-0")),
    update_extent(b"docs/a file with spaces.txt", 0, 1 << 20),
    update_extent(b"docs/a file with spaces.txt", 1 << 20, 4096),
    # A reflinked extent is sent as a clone, not as data.
    command(CMD_CLONE, tlv(ATTR_PATH, b"b"), tlv(ATTR_SIZE, struct.pack("<Q", 1 << 30))),
    command(CMD_END),
)


def test_estimate_is_the_stream_plus_the_extents_it_leaves_out():
    sizer = SendStreamSizer()
    sizer.feed(NO_DATA_STREAM)
    assert sizer.data_bytes == (1 << 20) + 4096
    assert sizer.estimate == len(NO_DATA_STREAM) + (1 << 20) + 4096


def test_chunk_boundaries_do_not_matter():
    sizer = SendStreamSizer()
    for i in range(len(NO_DATA_STREAM)):
        sizer.feed(NO_DATA_STREAM[i : i + 1])
    assert sizer.data_bytes == (1 << 20) + 4096


def test_protocol_version_2_streams_are_measured_the_same():
    sizer = SendStreamSizer()
    sizer.feed(stream(update_extent(b"f", 0, 8192), command(CMD_END), version=2))
    assert sizer.data_bytes == 8192


def test_rejects_output_that_is_not_a_send_stream():
    with pytest.raises(ValueError):
        SendStreamSizer().feed(b"ERROR: not a send stream at all")


def test_no_data_argv_keeps_the_parent():
    send = ["btrfs", "send", "-p", "/snaps/home/a", "/snaps/home/b"]
    assert no_data_argv(send) == [
        "btrfs", "send", "--no-data", "-p", "/snaps/home/a", "/snaps/home/b"
    ]


def test_no_data_argv_refuses_anything_but_btrfs_send():
    with pytest.raises(ValueError):
        no_data_argv(["ssh", "host", "btrfs", "send", "/x"])


def run_sync(estimate: SendSizeEstimate) -> SendSizeEstimate:
    estimate.pending = True
    estimate._run()
    return estimate


def test_estimate_runs_the_no_data_send(runner):
    runner.expect_stream("--no-data", NO_DATA_STREAM)
    estimate = run_sync(SendSizeEstimate(["btrfs", "send", "/snaps/home/b"], runner))
    assert estimate.total == len(NO_DATA_STREAM) + (1 << 20) + 4096
    assert estimate.pending is False
    assert runner.called_with("btrfs send --no-data /snaps/home/b")


def test_failed_send_gives_no_estimate(runner):
    runner.expect_stream("--no-data", b"", returncode=1)
    estimate = run_sync(SendSizeEstimate(["btrfs", "send", "/snaps/home/b"], runner))
    assert estimate.total is None
    assert estimate.pending is False


def test_missing_btrfs_gives_no_estimate(runner):
    estimate = run_sync(SendSizeEstimate(["btrfs", "send", "/snaps/home/b"], runner))
    assert estimate.total is None
    assert estimate.pending is False


def test_cancelled_estimate_reports_nothing(runner):
    runner.expect_stream("--no-data", NO_DATA_STREAM)
    estimate = SendSizeEstimate(["btrfs", "send", "/snaps/home/b"], runner)
    estimate.cancel()
    run_sync(estimate)
    assert estimate.total is None


def test_start_finishes_in_the_background(runner):
    runner.expect_stream("--no-data", NO_DATA_STREAM)
    estimate = SendSizeEstimate(["btrfs", "send", "/snaps/home/b"], runner).start()
    for _ in range(200):
        if not estimate.pending:
            break
        time.sleep(0.01)
    assert estimate.total == len(NO_DATA_STREAM) + (1 << 20) + 4096


def slow_send_argv(script: str) -> list[str]:
    """A stand-in for ``btrfs send --no-data`` that is still walking metadata."""
    header = repr(SEND_STREAM_MAGIC + struct.pack("<I", 1))
    return [
        sys.executable,
        "-c",
        f"import sys, time, signal\n{script}\n"
        f"sys.stdout.buffer.write({header}); sys.stdout.flush(); time.sleep(60)",
    ]


@pytest.mark.parametrize(
    "script",
    ["", "signal.signal(signal.SIGTERM, signal.SIG_IGN)"],
    ids=["terminates", "ignores-sigterm"],
)
def test_cancel_returns_only_after_the_send_has_exited(monkeypatch, script):
    """Rollback and retention delete the snapshot and parent right after the
    transfer; the kernel refuses that while a send still runs on them."""
    monkeypatch.setattr(SendSizeEstimate, "TERMINATE_GRACE_SECONDS", 0.5)
    estimate = SendSizeEstimate(["btrfs", "send", "/snaps/home/b"], Runner())
    estimate.argv = slow_send_argv(script)
    estimate.start()
    for _ in range(200):
        if estimate._proc is not None:
            break
        time.sleep(0.01)
    time.sleep(0.2)  # let it install its signal handler
    estimate.cancel()
    assert estimate._proc.poll() is not None
    assert estimate.total is None
    assert estimate.pending is False
