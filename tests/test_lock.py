import os

import pytest

from btrfs_remote_backup.core.lock import RunLock
from btrfs_remote_backup.errors import LockError


def test_acquire_and_release(tmp_path):
    path = tmp_path / "run.lock"
    with RunLock(path):
        assert path.exists()
        assert path.read_text().strip() == str(os.getpid())
    # After release the lock is free again.
    with RunLock(path):
        pass


def test_second_holder_is_rejected(tmp_path):
    path = tmp_path / "run.lock"
    first = RunLock(path)
    first.acquire()
    try:
        with pytest.raises(LockError, match="already in progress"):
            RunLock(path).acquire()
    finally:
        first.release()


def test_lock_directory_is_created(tmp_path):
    path = tmp_path / "nested" / "dir" / "run.lock"
    with RunLock(path):
        assert path.exists()


def test_release_is_idempotent(tmp_path):
    lock = RunLock(tmp_path / "run.lock")
    lock.acquire()
    lock.release()
    lock.release()


def test_error_message_names_the_holder(tmp_path):
    path = tmp_path / "run.lock"
    first = RunLock(path)
    first.acquire()
    try:
        with pytest.raises(LockError) as excinfo:
            RunLock(path).acquire()
        assert str(os.getpid()) in str(excinfo.value)
    finally:
        first.release()
