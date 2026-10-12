"""Progress of a daemon-run backup in the terminal.

``btrfs-remote-backup backup`` shows the same figures as the status window,
computed by the same :class:`~..gui.progress.TransferMonitor`: one title line
per step, then sent bytes, the share done of the estimated stream size and
the remaining time, the stream rate of the last second, the rate at which
data reaches a local destination disk, and the elapsed time.

On a terminal the figures are one line rewritten every second.  Redirected
to a file or a pipe they are printed as plain lines every
:data:`PLAIN_INTERVAL` updates instead, so a log does not grow by a line per
second.
"""

from __future__ import annotations

import shutil
from typing import TextIO

from ..core.transfer import format_bytes, format_duration, format_speed
from ..gui.progress import (
    TransferFigures,
    TransferMonitor,
    progress_text,
    progress_title,
    remaining_text,
    stall_warning,
)
from ..i18n import _

#: Updates between two figure lines when the output is not a terminal.
PLAIN_INTERVAL = 10
_CLEAR_LINE = "\r\x1b[K"


def format_figures(figures: TransferFigures) -> str:
    """``Sent: … Progress: … Remaining: … Speed: … Written to disk: … Elapsed: …``.

    The share and the remaining time come early: a live line is cut at the
    terminal width, and they are what a narrow terminal should still show.
    """
    parts = [f"{_('Sent:')} {format_bytes(figures.bytes_sent)}"]
    share = progress_text(figures)
    if share is not None:
        parts.append(f"{_('Progress:')} {share}")
    remaining = remaining_text(figures)
    if remaining is not None:
        parts.append(f"{_('Remaining:')} {remaining}")
    parts.append(f"{_('Speed:')} {format_speed(figures.speed)}")
    if figures.disk_speed is not None:
        parts.append(f"{_('Written to disk:')} {format_speed(figures.disk_speed)}")
    parts.append(f"{_('Elapsed:')} {format_duration(figures.elapsed)}")
    return "   ".join(parts)


class CliProgress:
    """Renders successive ``GetStatus`` dicts; call :meth:`update` once per second."""

    def __init__(self, stream: TextIO, *, live: bool) -> None:
        self.stream = stream
        self.live = live
        self.monitor = TransferMonitor()
        self._title_key: tuple[str, ...] | None = None
        self._warned = False
        self._line_drawn = False
        self._updates = 0

    def update(self, now: float, status: dict[str, str]) -> None:
        figures = self.monitor.update(now, status)
        # The transfer message changes with every sample and its figures are
        # on the stats line, so the transfer gets one title; any other step
        # gets one per message.
        message = "" if figures.stage == "transfer" else figures.message
        key = (figures.source, figures.stage, message, str(figures.paused))
        if key != self._title_key:
            self._print(progress_title(figures))
            self._title_key = key

        warning = stall_warning(figures)
        if warning and not self._warned:
            self._print(warning)
        self._warned = warning is not None

        line = "  " + format_figures(figures)
        if self.live:
            width = shutil.get_terminal_size((100, 24)).columns - 1
            self.stream.write(_CLEAR_LINE + line[:width])
            self._line_drawn = True
        elif self._updates % PLAIN_INTERVAL == 0:
            self.stream.write(line + "\n")
        self._updates += 1
        self.stream.flush()

    def finish(self) -> None:
        """End the live line so later output starts on a fresh line."""
        if self._line_drawn:
            self.stream.write("\n")
            self.stream.flush()
            self._line_drawn = False

    def _print(self, text: str) -> None:
        if self._line_drawn:
            self.stream.write(_CLEAR_LINE)
            self._line_drawn = False
        self.stream.write(text + "\n")
