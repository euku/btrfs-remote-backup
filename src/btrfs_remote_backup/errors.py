"""Exception hierarchy for btrfs-remote-backup."""

from __future__ import annotations


class BtrfsRemoteBackupError(Exception):
    """Base class for all errors raised by this package."""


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
