"""Exception hierarchy for btrfs-remote-backup."""

from __future__ import annotations


class BtrfsRemoteBackupError(Exception):
    """Base class for all errors raised by this package."""


def summarize_error(message: str) -> str:
    """One line for status summaries and notifications.

    Usually the first line, which carries the cause.  A failed command's first
    line is only the argv, though; its last stderr line says what went wrong
    (e.g. "Read-only file system"), so it is appended.
    """
    lines = [line.strip() for line in message.splitlines() if line.strip()]
    if not lines:
        return ""
    if lines[0].startswith("command failed (") and len(lines) > 1:
        return f"{lines[0]}: {lines[-1]}"
    return lines[0]


class ConfigError(BtrfsRemoteBackupError):
    """Configuration file is missing, malformed or semantically invalid."""


class CommandError(BtrfsRemoteBackupError):
    """A local or remote command exited non-zero."""

    def __init__(self, argv: list[str], returncode: int, stderr: str = "") -> None:
        self.argv = argv
        self.returncode = returncode
        self.stderr = stderr.strip()
        rendered = " ".join(argv)
        message = f"command failed ({returncode}): {rendered}"
        if self.stderr:
            message = f"{message}\n{self.stderr}"
        super().__init__(message)


class BtrfsError(BtrfsRemoteBackupError):
    """A btrfs-level precondition was not met."""


class RemoteError(BtrfsRemoteBackupError):
    """The remote destination is unreachable or misconfigured."""


class TransferError(BtrfsRemoteBackupError):
    """A send/receive pipeline failed."""


class FullSendRequired(BtrfsRemoteBackupError):
    """No usable parent snapshot exists and full sends are not permitted."""


class LockError(BtrfsRemoteBackupError):
    """Another instance holds the run lock."""


class BackupCancelled(BtrfsRemoteBackupError):
    """The user cancelled the run; partial results have been rolled back."""
