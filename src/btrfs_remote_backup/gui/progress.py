"""Transfer progress for the status window, free of Qt.

The status window polls ``GetStatus`` once per second and feeds the byte
counter into a :class:`SpeedSampler`.  Sampling on the GUI's own clock, rather
than appending a point per ``ProgressChanged`` signal, is what makes the chart
advance regularly: signals arrive in bursts while data flows and not at all
when the transfer is stuck.  A stuck transfer therefore shows as speed 0.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass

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
