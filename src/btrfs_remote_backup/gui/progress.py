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

The daemon estimates the size of the send stream (core/estimate.py) and
reports ``stream_total`` with ``stream_bytes``, the bytes btrfs send has
produced so far.  Both are uncompressed, unlike ``bytes_sent``, so they give
the share done and, with the stream rate of the last minute, the remaining
time.  An average over a minute rather than the last second keeps the
remaining time from jumping with every page-cache burst.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass

from ..core.transfer import format_bytes, format_duration
from ..i18n import _

#: Width of the speed chart's time window.
CHART_SECONDS = 60
#: Seconds without new bytes before the window calls the transfer stalled.
STALL_SECONDS = 30
#: Window of the stream rate the remaining time is computed from.
ETA_WINDOW_SECONDS = 60
#: Seconds of samples needed before a remaining time is shown.
ETA_MIN_SECONDS = 5
#: Highest share shown while the transfer runs: the estimate can be short.
MAX_RUNNING_PERCENT = 99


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


class RateWindow:
    """Average rate of a growing byte counter over the last ``window`` seconds."""

    def __init__(self, window: float = ETA_WINDOW_SECONDS) -> None:
        self.window = window
        self.samples: deque[tuple[float, int]] = deque()

    def reset(self) -> None:
        self.samples.clear()

    def sample(self, now: float, total: int) -> float | None:
        """Record ``total`` at ``now``; the rate, or None with too few samples."""
        if self.samples and total < self.samples[-1][1]:
            self.samples.clear()  # the counter restarted for the next source
        self.samples.append((now, total))
        while len(self.samples) > 2 and self.samples[1][0] <= now - self.window:
            self.samples.popleft()
        first_time, first_total = self.samples[0]
        span = now - first_time
        if span < ETA_MIN_SECONDS:
            return None
        return (total - first_total) / span


def remaining_seconds(done: int, total: int, rate: float | None) -> float | None:
    """Seconds until ``total`` at ``rate``; None when it cannot be told.

    None when nothing moves, and when the stream already exceeds the estimate,
    because then the estimate says nothing about how much is left.
    """
    if rate is None or rate <= 0 or done >= total:
        return None
    return (total - done) / rate


def share_done(done: int, total: int) -> int:
    """Whole percent done, capped below 100 while the transfer still runs."""
    if total <= 0:
        return 0
    return max(0, min(done * 100 // total, MAX_RUNNING_PERCENT))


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
    stalled: float = 0.0
    #: Bytes btrfs send has produced (before compression).
    stream_bytes: int = 0
    #: Estimated size of the send stream; None when there is no estimate.
    stream_total: int | None = None
    #: True while the daemon is still estimating the size.
    estimating: bool = False
    #: Estimated seconds left; None when unknown.
    remaining: float | None = None

    @property
    def has_disk(self) -> bool:
        return self.disk_speed is not None

    @property
    def percent(self) -> int | None:
        """Share of the stream done, or None without an estimate."""
        if self.stream_total is None:
            return None
        return share_done(self.stream_bytes, self.stream_total)


class TransferMonitor:
    """Turns successive ``GetStatus`` dicts into :class:`TransferFigures`."""

    def __init__(self) -> None:
        self.stream = SpeedSampler()
        self.disk = SpeedSampler()
        self.eta_rate = RateWindow()

    def reset(self) -> None:
        self.stream.reset()
        self.disk.reset()
        self.eta_rate.reset()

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

        paused = status.get("transfer_paused") == "true"
        stage = status.get("stage", "")
        stream_bytes = int(float(status.get("stream_bytes") or 0))
        total_field = status.get("stream_total", "")
        stream_total = int(total_field) if total_field.isdigit() else None
        remaining = None
        if stage != "transfer" or paused:
            # A pause would drag the average down for a minute after it.
            self.eta_rate.reset()
        else:
            rate = self.eta_rate.sample(now, stream_bytes)
            if stream_total is not None:
                remaining = remaining_seconds(stream_bytes, stream_total, rate)
        return TransferFigures(
            source=status.get("source", ""),
            stage=stage,
            message=status.get("message", ""),
            paused=paused,
            bytes_sent=bytes_sent,
            speed=speed,
            disk_speed=disk_speed,
            elapsed=float(status.get("elapsed") or 0),
            stalled=stalled,
            stream_bytes=stream_bytes,
            stream_total=stream_total,
            estimating=total_field == "estimating",
            remaining=remaining,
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


def progress_text(figures: TransferFigures) -> str | None:
    """"42% of about 12.3 GB", or None when there is nothing to show."""
    if figures.stage != "transfer":
        return None
    if figures.estimating:
        return _("estimating size…")
    if figures.stream_total is None:
        return None
    return _("{percent}% of about {total}").format(
        percent=figures.percent, total=format_bytes(figures.stream_total)
    )


def remaining_text(figures: TransferFigures) -> str | None:
    """"about 12:34", "—" while unknown, None without an estimate."""
    if figures.stage != "transfer" or figures.stream_total is None:
        return None
    if figures.paused or figures.remaining is None:
        return "—"
    return _("about {duration}").format(duration=format_duration(figures.remaining))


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
