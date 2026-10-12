"""Progress of `btrfs-remote-backup backup` while the daemon runs the backup."""

from __future__ import annotations

import importlib
import io
from types import SimpleNamespace

import pytest

from btrfs_remote_backup.cli import progress as cli_progress
from btrfs_remote_backup.cli.progress import CliProgress

MIB = 1024 * 1024
# The package exports a ``main`` function that hides the module of that name.
cli = importlib.import_module("btrfs_remote_backup.cli.main")


def status(stage="transfer", sent=0, disk: int | None = None, **extra) -> dict[str, str]:
    return {
        "state": "running",
        "source": "home",
        "stage": stage,
        "message": extra.pop("message", f"{stage} message"),
        "bytes_sent": str(sent),
        "disk_written": "" if disk is None else str(disk),
        "elapsed": str(extra.pop("elapsed", 0)),
        "transfer_paused": extra.pop("transfer_paused", "false"),
        "stream_bytes": str(extra.pop("stream", sent)),
        "stream_total": extra.pop("stream_total", ""),
    }


def test_live_line_shows_the_last_second_of_stream_and_disk():
    out = io.StringIO()
    progress = CliProgress(out, live=True)
    progress.update(0.0, status("preflight", message="checking /media/backup"))
    progress.update(1.0, status(sent=0, disk=0, message="full send: btrfs send …"))
    progress.update(2.0, status(sent=500 * MIB, disk=10 * MIB, elapsed=2))
    # The stream stalls on the full write cache; the disk keeps writing.
    progress.update(3.0, status(sent=500 * MIB, disk=21 * MIB, elapsed=3))
    progress.finish()
    text = out.getvalue()
    assert "Backing up home — checking /media/backup\n" in text
    # One title for the whole transfer, not one per changing message.
    assert text.count("Backing up home — full send: btrfs send …\n") == 1
    assert "transfer message" not in text
    assert "\r\x1b[K  Sent: 500 MB   Speed: 500.0 MB/s   Written to disk: 10.0 MB/s" in text
    assert (
        "\r\x1b[K  Sent: 500 MB   Speed: 0 B/s   Written to disk: 11.0 MB/s   Elapsed: 0:03"
        in text
    )
    assert text.endswith("\n")


def test_ssh_destination_has_no_disk_figure():
    out = io.StringIO()
    progress = CliProgress(out, live=True)
    progress.update(0.0, status(sent=0))
    progress.update(1.0, status(sent=2048, elapsed=1))
    assert "Sent: 2.0 KB   Speed: 2.0 KB/s   Elapsed: 0:01" in out.getvalue()
    assert "Written to disk" not in out.getvalue()


def test_pause_and_stall_get_their_own_lines():
    out = io.StringIO()
    progress = CliProgress(out, live=True)
    for t in range(33):
        progress.update(float(t), status(sent=100))
    progress.update(33.0, status(sent=100, transfer_paused="true"))
    text = out.getvalue()
    assert text.count("No data has been transferred for 0:30.") == 1
    assert "Backing up home — paused\n" in text


def test_plain_output_prints_a_figure_line_every_tenth_update():
    out = io.StringIO()
    progress = CliProgress(out, live=False)
    for t in range(21):
        progress.update(float(t), status(sent=t * 1024, disk=t * 512))
    progress.finish()
    text = out.getvalue()
    assert "\r" not in text and "\x1b" not in text
    figure_lines = [line for line in text.splitlines() if line.startswith("  Sent:")]
    assert len(figure_lines) == 3
    assert figure_lines[1] == (
        "  Sent: 10.0 KB   Speed: 1.0 KB/s   Written to disk: 512 B/s   Elapsed: 0:00"
    )


def test_figures_use_the_translated_labels():
    from btrfs_remote_backup.i18n import setup_i18n

    setup_i18n("de")
    out = io.StringIO()
    progress = CliProgress(out, live=False)
    progress.update(0.0, status(sent=0, disk=0))
    text = out.getvalue()
    assert "Gesendet:" in text and "Auf Platte geschrieben:" in text


# ---- the wait loop -----------------------------------------------------------


class FakeClient:
    def __init__(self, statuses: list[dict[str, str]]) -> None:
        self.statuses = statuses

    async def connect(self) -> None:
        pass

    async def start_backup(self, sources, full) -> bool:
        return True

    async def get_status(self) -> dict[str, str]:
        return self.statuses.pop(0)


@pytest.fixture
def daemon(monkeypatch):
    """Polls happen 0.5 s apart; returns the client so tests set its answers."""
    clock = iter(x * 0.5 for x in range(1000))
    # Only the CLI's clock: the event loop keeps the real one.
    monkeypatch.setattr(cli, "time", SimpleNamespace(monotonic=lambda: next(clock)))

    async def no_sleep(_seconds):
        pass

    monkeypatch.setattr(cli.asyncio, "sleep", no_sleep)
    client = FakeClient([])
    monkeypatch.setattr("btrfs_remote_backup.gui.client.DBusBackupClient", lambda: client)
    return client


async def test_backup_command_shows_progress_once_per_second(daemon, monkeypatch):
    seen: list[float] = []
    monkeypatch.setattr(
        cli_progress.CliProgress, "update", lambda self, now, _status: seen.append(now)
    )
    daemon.statuses = [status(sent=n) for n in range(5)] + [{"state": "idle"}]
    assert await cli._daemon_backup([], False) == 0
    assert seen == [0.0, 1.0, 2.0]


async def test_quiet_backup_shows_no_progress(daemon, capsys):
    daemon.statuses = [status(sent=1), {"state": "error", "last_error": "boom"}]
    assert await cli._daemon_backup([], False, show_progress=False) == 1
    assert capsys.readouterr().err == ""


def test_line_shows_share_and_remaining_time_with_an_estimate():
    out = io.StringIO()
    progress = CliProgress(out, live=True)
    for t in range(0, 11):
        progress.update(
            float(t),
            status(sent=t * 50 * MIB, stream=t * 100 * MIB, stream_total=str(2000 * MIB),
                   elapsed=t),
        )
    progress.finish()
    last = out.getvalue().rsplit("\r\x1b[K", 1)[-1]
    assert "Progress: 50% of about 2.0 GB   Remaining: about 0:10   Speed:" in last


def test_line_says_while_the_size_is_being_estimated():
    out = io.StringIO()
    progress = CliProgress(out, live=False)
    progress.update(0.0, status(sent=0, stream_total="estimating"))
    assert "Progress: estimating size…" in out.getvalue()
    assert "Remaining:" not in out.getvalue()
