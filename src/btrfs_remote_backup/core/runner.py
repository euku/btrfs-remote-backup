"""Subprocess execution helpers.

Every command is executed as an argument list -- never through a shell -- so
that user-controlled paths can never be interpreted as shell syntax.  This is
the main hardening difference versus the original shell script, which
interpolated paths into remote ``ssh`` command strings.
"""

from __future__ import annotations

import logging
import shlex
import subprocess
from dataclasses import dataclass, field

from ..errors import CommandError

log = logging.getLogger(__name__)


@dataclass
class CompletedCommand:
    argv: list[str]
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    def lines(self) -> list[str]:
        return [line for line in self.stdout.splitlines() if line.strip()]


@dataclass
class Runner:
    """Executes commands, optionally in dry-run mode."""

    dry_run: bool = False
    timeout: int | None = None
    _dry_run_log: list[list[str]] = field(default_factory=list, repr=False)

    def run(
        self,
        argv: list[str],
        *,
        check: bool = True,
        input_text: str | None = None,
        mutating: bool = True,
    ) -> CompletedCommand:
        """Run ``argv`` and capture its output.

        ``mutating=False`` marks read-only commands, which are executed even in
        dry-run mode so that planning logic still sees real data.
        """
        rendered = shlex.join(argv)
        if self.dry_run and mutating:
            log.info("[dry-run] %s", rendered)
            self._dry_run_log.append(list(argv))
            return CompletedCommand(list(argv), 0, "", "")

        log.debug("exec: %s", rendered)
        try:
            proc = subprocess.run(  # noqa: S603 - argv list, never shell=True
                argv,
                input=input_text,
                capture_output=True,
                text=True,
                timeout=self.timeout,
            )
        except FileNotFoundError as exc:
            if check:
                raise CommandError(list(argv), 127, f"{argv[0]}: command not found") from exc
            return CompletedCommand(list(argv), 127, "", f"{argv[0]}: command not found")
        result = CompletedCommand(list(argv), proc.returncode, proc.stdout, proc.stderr)
        if check and not result.ok:
            raise CommandError(list(argv), proc.returncode, proc.stderr)
        return result

    def popen(self, argv: list[str]) -> subprocess.Popen[bytes]:
        """Start a read-only command whose binary stdout the caller streams.

        For output too large to capture, such as a ``btrfs send --no-data``
        stream.  The caller reads ``stdout`` and ``stderr`` and waits.
        """
        log.debug("exec (streamed): %s", shlex.join(argv))
        return subprocess.Popen(  # noqa: S603 - argv list, never shell=True
            argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )

    @property
    def dry_run_log(self) -> list[list[str]]:
        """Commands that were skipped because of dry-run mode."""
        return list(self._dry_run_log)
