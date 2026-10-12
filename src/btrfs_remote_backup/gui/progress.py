"""Transfer progress for the status window and the CLI, free of Qt.

The status window and ``btrfs-remote-backup backup`` poll ``GetStatus`` once
per second and feed the byte counters into a :class:`TransferMonitor`, so
both show the same figures: the rate of the last second, not an average.

For a local destination the daemon also reports ``disk_written``, the bytes
that actually reached the disk.  A second sampler turns it into the write
rate, which stays steady while the stream rate alternates between page-cache
bursts and 0 (see core/diskio.py).

Sampling on the client's own clock, rather than per ``ProgressChanged``
signal, is what makes the figures advance regularly: signals arrive in bursts
while data flows and not at all when the transfer is stuck.  A stuck transfer
therefore shows as speed 0.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass

from ..core.transfer import format_duration
from ..i18n import _

#: Width of the speed chart's time window.
CHART_SECONDS = 60
#: Seconds without new bytes before the window calls the transfer stalled.
STALL_SECONDS = 30


@dataclass(frozen=True)
class SpeedSample:
    time: float
    bps: float


class SpeedSampler:
    """Turns a growing byte counter into one speed sample per poll."""

    def __init__(self, window: float = CHART_SECONDS) -> None:
        self.window = window
        self.samples: deque[SpeedSample] = deque()
        self._last_time: float | None = None
        self._last_bytes = 0
        self._last_change: float | None = None

    def reset(self) -> None:
        self.samples.clear()
        self._last_time = None
        self._last_bytes = 0
        self._last_change = None

    def sample(self, now: float, bytes_sent: int) -> float:
        """Record the counter at ``now``; return the speed since the last call."""
        if self._last_time is None or bytes_sent < self._last_bytes:
            # First sample, or the counter restarted for the next source.
            speed = 0.0
            self._last_change = now
        else:
            delta = bytes_sent - self._last_bytes
            speed = delta / max(now - self._last_time, 1e-6)
            if delta > 0:
                self._last_change = now
        self._last_time = now
        self._last_bytes = bytes_sent
        self.samples.append(SpeedSample(now, speed))
        while self.samples and self.samples[0].time < now - self.window:
            self.samples.popleft()
        return speed

    @property
    def current(self) -> float:
        return self.samples[-1].bps if self.samples else 0.0

    def stalled_for(self, now: float) -> float:
        """Seconds since the counter last moved (0 before the first sample)."""
        if self._last_change is None:
            return 0.0
        return max(now - self._last_change, 0.0)

    def points(self, now: float) -> list[tuple[float, float]]:
        """``(seconds_ago, bps)`` pairs inside the window, oldest first."""
        return [(now - s.time, s.bps) for s in self.samples if now - s.time <= self.window]


@dataclass(frozen=True)
class TransferFigures:
    """What a client shows about the running backup at one poll."""

    source: str
    stage: str
    message: str
    paused: bool
    bytes_sent: int
    #: Stream rate during the last second.
    speed: float
    #: Rate at which data reached the destination disk during the last
    #: second; None when the daemon cannot see the disk (SSH destination).
    disk_speed: float | None
    elapsed: float
    #: Seconds without progress; a disk that still writes counts as progress.
    stalled: float

    @property
    def has_disk(self) -> bool:
        return self.disk_speed is not None


class TransferMonitor:
    """Turns successive ``GetStatus`` dicts into :class:`TransferFigures`."""

    def __init__(self) -> None:
        self.stream = SpeedSampler()
        self.disk = SpeedSampler()

    def reset(self) -> None:
        self.stream.reset()
        self.disk.reset()

    def update(self, now: float, status: dict[str, str]) -> TransferFigures:
        bytes_sent = int(float(status.get("bytes_sent") or 0))
        # Outside the transfer stage the counter is 0, so the speed is too.
        speed = self.stream.sample(now, bytes_sent)
        stalled = self.stream.stalled_for(now)
        disk_field = status.get("disk_written", "")
        disk_speed: float | None = None
        if disk_field != "":
            disk_speed = self.disk.sample(now, int(float(disk_field)))
            # A stream held back by the write cache is not stuck while the
            # disk is still writing.
            stalled = min(stalled, self.disk.stalled_for(now))
        else:
            self.disk.reset()
        return TransferFigures(
            source=status.get("source", ""),
            stage=status.get("stage", ""),
            message=status.get("message", ""),
            paused=status.get("transfer_paused") == "true",
            bytes_sent=bytes_sent,
            speed=speed,
            disk_speed=disk_speed,
            elapsed=float(status.get("elapsed") or 0),
            stalled=stalled,
        )

    def chart_points(self, now: float, figures: TransferFigures) -> list[tuple[float, float]]:
        """The disk rate when there is one, the stream rate otherwise."""
        return (self.disk if figures.has_disk else self.stream).points(now)


def progress_title(figures: TransferFigures) -> str:
    """"Backing up home — <what it does>" for the window and the CLI."""
    if figures.source:
        title = _("Backing up {source}").format(source=figures.source)
    else:
        title = _("Backing up")
    if figures.paused:
        return f"{title} — " + _("paused")
    if figures.message:
        return f"{title} — {figures.message}"
    return title


def stall_warning(figures: TransferFigures) -> str | None:
    """The warning for a transfer that has not moved for a while, or None."""
    if figures.stage != "transfer" or figures.paused or figures.stalled < STALL_SECONDS:
        return None
    return _(
        "No data has been transferred for {duration}. "
        "The connection or the destination may be stuck; you can "
        "cancel the backup and try again."
    ).format(duration=format_duration(figures.stalled))


def chart_title(disk: bool, seconds: int = CHART_SECONDS) -> str:
    """Caption of the speed chart, which plots the disk rate when it has one."""
    if disk:
        return _("Written to disk (last {seconds} seconds):").format(seconds=seconds)
    return _("Speed (last {seconds} seconds):").format(seconds=seconds)


def nice_ceiling(value: float) -> float:
    """Smallest 1, 2, 2.5 or 5 x 10^n that is >= ``value`` (at least 1)."""
    if value <= 1:
        return 1.0
    exponent = math.floor(math.log10(value))
    base = 10.0**exponent
    for factor in (1, 2, 2.5, 5, 10):
        if factor * base >= value:
            return factor * base
    return 10 * base  # pragma: no cover - the loop always returns


def speed_axis(peak_bps: float, steps: int = 4) -> list[float]:
    """Y-axis tick values from 0 to a round maximum covering ``peak_bps``.

    Rounded in the unit the labels use (B/s, KB/s, MB/s, GB/s; powers of
    1024), so the ticks read 0 / 2.5 / 5 / 7.5 / 10 MB/s rather than 2.4,
    4.8, ... after conversion.
    """
    # At least ~1 KB/s, so an idle or stalled chart still has readable labels.
    peak = max(peak_bps, 1024.0) * 1.1
    unit = 1.0
    while peak / unit >= 1024 and unit < 1024**3:
        unit *= 1024
    top = nice_ceiling(peak / unit) * unit
    return [top * i / steps for i in range(steps + 1)]


def time_axis(window: int = CHART_SECONDS, step: int = 15) -> list[tuple[int, str]]:
    """X-axis ticks as ``(seconds_ago, label)``, oldest first."""
    return [(ago, "now" if ago == 0 else f"-{ago}s") for ago in range(window, -1, -step)]
