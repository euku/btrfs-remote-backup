import sys
import threading
import time

import pytest

from btrfs_remote_backup.core import transfer
from btrfs_remote_backup.core.runner import Runner
from btrfs_remote_backup.core.transfer import (
    TransferControl,
    TransferCounters,
    build_pipeline,
    render_pipeline,
    run_pipeline,
)
from btrfs_remote_backup.errors import BackupCancelled

SEND = ["btrfs", "send", "-p", "/snaps/home/a", "/snaps/home/b"]
RECEIVE_LOCAL = ["btrfs", "receive", "/mnt/backup/home/incoming"]
RECEIVE_SSH = ["ssh", "-p", "22022", "host", "sudo -n btrfs receive /d/incoming"]


def test_plain_pipeline_has_two_stages():
    stages = build_pipeline(SEND, RECEIVE_LOCAL, compression="none", remote=False)
    assert stages == [SEND, RECEIVE_LOCAL]


def test_auto_compression_is_off_for_local(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    stages = build_pipeline(SEND, RECEIVE_LOCAL, compression="auto", remote=False)
    assert all("zstd" not in stage[0] for stage in stages)


def test_auto_compression_is_on_for_remote(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    stages = build_pipeline(SEND, RECEIVE_SSH, compression="auto", remote=True)
    assert stages[1][0] == "zstd"
    # Decompression happens on the far end, inside the ssh command.
    assert stages[-1][0] == "ssh"
    assert stages[-1][-1].startswith("zstd -d -c | ")


def test_compression_skipped_when_zstd_missing(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)
    stages = build_pipeline(SEND, RECEIVE_SSH, compression="zstd", remote=True)
    assert len(stages) == 2


def test_bandwidth_limit_inserts_pv(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    stages = build_pipeline(
        SEND, RECEIVE_LOCAL, compression="none", bandwidth_limit_kbps=2048, remote=False
    )
    assert ["pv", "-q", "-L", "2048k"] in stages


def test_local_decompression_wraps_in_sh(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    stages = build_pipeline(SEND, RECEIVE_LOCAL, compression="zstd", remote=False)
    assert stages[-1][0] == "sh"
    assert "zstd -d -c | btrfs receive" in stages[-1][-1]


def test_callable_receiver_provides_compressed_argv(monkeypatch):
    """Destination backends that know how to safely decompress expose it
    via a callable that returns the right argv for each case."""
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    calls: list[bool] = []

    def receive(compressed: bool) -> list[str]:
        calls.append(compressed)
        return ["ssh", "host", "receive-zstd" if compressed else "receive"]

    stages = build_pipeline(SEND, receive, compression="zstd", remote=True)
    assert calls == [True]
    assert stages[-1][-1] == "receive-zstd"


def test_callable_receiver_uncompressed(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)
    calls: list[bool] = []

    def receive(compressed: bool) -> list[str]:
        calls.append(compressed)
        return ["ssh", "host", "receive"]

    stages = build_pipeline(SEND, receive, compression="zstd", remote=True)
    assert calls == [False]
    assert stages[-1][-1] == "receive"


def test_auto_compression_uses_callable_result(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    stages = build_pipeline(
        SEND,
        lambda compressed: ["ssh", "host", "recv-z" if compressed else "recv"],
        compression="auto",
        remote=True,
    )
    assert stages[1][0] == "zstd"
    assert stages[-1][-1] == "recv-z"


def test_compression_disabled_when_receiver_cannot_decompress(monkeypatch):
    """Regression guard: when a remote helper doesn't know receive-zstd we must
    NOT add zstd to the pipeline, otherwise the transfer fails with
    'unsupported verb'."""
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    stages = build_pipeline(
        SEND,
        lambda compressed: ["ssh", "host", "recv-z" if compressed else "recv"],
        compression="zstd",
        remote=True,
        receiver_supports_zstd=False,
    )
    assert all(stage[0] != "zstd" for stage in stages)
    assert stages[-1][-1] == "recv"


def test_render_pipeline():
    rendered = render_pipeline([["a", "b c"], ["d"]])
    assert rendered == "a 'b c' | d"


def test_dry_run_executes_nothing(tmp_path):
    marker = tmp_path / "created"
    stages = [["touch", str(marker)], ["cat"]]
    result = run_pipeline(stages, Runner(dry_run=True))
    assert result.ok
    assert not marker.exists()


def test_successful_pipeline_reports_both_ends():
    stages = [
        [sys.executable, "-c", "print('hello')"],
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
    ]
    result = run_pipeline(stages, Runner())
    assert result.ok
    assert result.send_returncode == 0
    assert result.receive_returncode == 0


def test_failing_sender_is_distinguishable():
    stages = [
        [sys.executable, "-c", "import sys; sys.stderr.write('send boom'); sys.exit(3)"],
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
    ]
    result = run_pipeline(stages, Runner())
    assert not result.ok
    assert result.send_returncode == 3
    assert result.receive_returncode == 0
    assert "send boom" in result.send_stderr


def test_failing_receiver_is_distinguishable():
    stages = [
        [sys.executable, "-c", "print('data')"],
        [sys.executable, "-c", "import sys; sys.stderr.write('recv boom'); sys.exit(4)"],
    ]
    result = run_pipeline(stages, Runner())
    assert not result.ok
    assert result.receive_returncode == 4
    assert "recv boom" in result.receive_stderr


def test_describe_leads_with_receive_error_and_drops_progress_lines():
    # Regression: the CLI showed only "At subvol …" and hid the ERROR line.
    result = transfer.TransferResult(
        send_returncode=-13,
        receive_returncode=1,
        send_stderr="At subvol /snaps/home/2026-10-12_09-40-13",
        receive_stderr=(
            "At subvol 2026-10-12_09-40-13\n"
            "ERROR: rename o258-16-0 -> eugo/.face.icon failed: Permission denied"
        ),
    )
    assert result.describe() == (
        "btrfs receive exited 1: "
        "ERROR: rename o258-16-0 -> eugo/.face.icon failed: Permission denied; "
        "btrfs send stopped because the receiver exited"
    )


def test_describe_keeps_a_failing_sender_separate():
    result = transfer.TransferResult(
        send_returncode=1,
        receive_returncode=0,
        send_stderr="At subvol /snaps/a\nERROR: send ioctl failed",
        receive_stderr="",
    )
    assert result.describe() == "btrfs send exited 1: ERROR: send ioctl failed"


def test_describe_blames_a_killed_sender_not_the_starved_receiver():
    # Regression (system test S1 test_killed_send_rolls_back): a killed send
    # leaves btrfs receive with a short read, and the summary blamed receive.
    result = transfer.TransferResult(
        send_returncode=-9,
        receive_returncode=1,
        send_stderr="At subvol /snaps/live/2026-01-05_13-00-00",
        receive_stderr=(
            "At subvol 2026-01-05_13-00-00\n"
            "ERROR: short read from stream: expected 49184 read 28662"
        ),
    )
    assert result.describe() == (
        "btrfs send exited -9: At subvol /snaps/live/2026-01-05_13-00-00; "
        "btrfs receive exited 1: ERROR: short read from stream: expected 49184 read 28662"
    )


# ---- progress, cancel and pause -------------------------------------------

# A producer that writes forever and a receiver that reads forever: only a
# cancel can end this pipeline.
ENDLESS_SEND = [
    sys.executable,
    "-c",
    "import sys, time\nwhile True:\n    sys.stdout.buffer.write(b'x' * 4096)\n"
    "    sys.stdout.flush()\n    time.sleep(0.01)",
]
DRAIN = [sys.executable, "-c", "import sys\nwhile sys.stdin.buffer.read(4096): pass"]


@pytest.fixture
def fast_ticks(monkeypatch):
    monkeypatch.setattr(transfer, "SPEED_SAMPLE_INTERVAL", 0.1)


def test_cancel_terminates_every_stage_and_raises(fast_ticks):
    control = TransferControl()
    threading.Timer(0.5, control.cancel.set).start()
    started = time.monotonic()
    with pytest.raises(BackupCancelled):
        run_pipeline([ENDLESS_SEND, DRAIN], Runner(), control=control)
    assert time.monotonic() - started < transfer.TERMINATE_GRACE_SECONDS + 2


def test_progress_is_reported_at_a_steady_rate(fast_ticks):
    samples: list[tuple[float, int, float]] = []
    control = TransferControl()
    threading.Timer(0.75, control.cancel.set).start()
    with pytest.raises(BackupCancelled):
        run_pipeline(
            [ENDLESS_SEND, DRAIN],
            Runner(),
            on_progress=lambda n, bps, _t: samples.append((time.monotonic(), n, bps)),
            control=control,
        )
    # One report per sample interval, not one per chunk of data.
    assert 4 <= len(samples) <= 10
    assert samples[-1][1] > 0


def test_pause_holds_back_data_and_reports_zero_speed(fast_ticks):
    samples: list[tuple[int, float]] = []
    control = TransferControl()
    control.pause.set()
    threading.Timer(0.6, control.cancel.set).start()
    with pytest.raises(BackupCancelled):
        run_pipeline(
            [ENDLESS_SEND, DRAIN],
            Runner(),
            on_progress=lambda n, bps, _t: samples.append((n, bps)),
            control=control,
        )
    assert samples, "paused transfers still report progress"
    assert all(n == 0 and bps == 0 for n, bps in samples)


def test_paused_transfer_completes_after_resume(fast_ticks):
    control = TransferControl()
    control.pause.set()
    threading.Timer(0.3, control.pause.clear).start()
    totals: list[int] = []
    result = run_pipeline(
        [[sys.executable, "-c", "print('x' * 100000)"], DRAIN],
        Runner(),
        on_progress=lambda n, _bps, _t: totals.append(n),
        control=control,
    )
    assert result.ok
    assert totals[-1] == 100001


def test_stalled_receiver_still_reports_zero_speed(fast_ticks):
    """A blocked write must not silence progress (stuck network)."""
    samples: list[float] = []
    control = TransferControl()
    threading.Timer(1.0, control.cancel.set).start()
    stuck_receiver = [sys.executable, "-c", "import time; time.sleep(60)"]
    with pytest.raises(BackupCancelled):
        run_pipeline(
            [ENDLESS_SEND, stuck_receiver],
            Runner(),
            on_progress=lambda _n, bps, _t: samples.append(bps),
            control=control,
        )
    # Once the pipe buffer is full nothing moves, but reports keep coming.
    assert len(samples) >= 5
    assert samples[-2] == 0


# Stands in for zstd: passes on half of what it reads.
HALVE = [
    sys.executable,
    "-c",
    "import sys\nwhile chunk := sys.stdin.buffer.read(4096):\n"
    "    sys.stdout.buffer.write(chunk[: len(chunk) // 2])",
]


def test_counters_tell_the_send_stream_from_the_wire(fast_ticks):
    counters = TransferCounters()
    result = run_pipeline(
        [[sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'x' * 400000)"],
         HALVE, DRAIN],
        Runner(),
        on_progress=lambda *_a: None,
        counters=counters,
    )
    assert result.ok
    assert counters.stream == 400000
    assert counters.wire == 200000


def test_without_stages_in_between_both_counters_agree(fast_ticks):
    counters = TransferCounters()
    result = run_pipeline(
        [[sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'x' * 300000)"], DRAIN],
        Runner(),
        on_progress=lambda *_a: None,
        counters=counters,
    )
    assert result.ok
    assert counters.stream == counters.wire == 300000


def test_cancel_also_ends_the_stream_counter(fast_ticks):
    control = TransferControl()
    counters = TransferCounters()
    threading.Timer(0.5, control.cancel.set).start()
    started = time.monotonic()
    with pytest.raises(BackupCancelled):
        run_pipeline([ENDLESS_SEND, HALVE, DRAIN], Runner(), control=control, counters=counters)
    assert time.monotonic() - started < transfer.TERMINATE_GRACE_SECONDS + 2
    assert counters.stream > 0
    for thread in threading.enumerate():
        if thread.name == "stream-counter":
            thread.join(timeout=2)
            assert not thread.is_alive()
