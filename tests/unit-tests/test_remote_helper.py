"""Security tests for the remote helper script.

The helper is the privilege boundary on the destination host: the backup SSH key
is restricted to it, so anything it can be tricked into running is effectively
root access on the backup server.  These tests run the real script.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

HELPER = Path(__file__).resolve().parents[2] / "remote" / "btrfs-remote-backup-helper"

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None, reason="bash is required to run the helper"
)


@pytest.fixture
def root(tmp_path):
    backup_root = tmp_path / "root"
    (backup_root / "home" / "transfer").mkdir(parents=True)
    return backup_root


def run(root: Path, *args: str, ssh_command: str | None = None):
    env = dict(os.environ, BTRFS_REMOTE_BACKUP_ROOT=str(root))
    if ssh_command is not None:
        env["SSH_ORIGINAL_COMMAND"] = ssh_command
    return subprocess.run(
        ["bash", str(HELPER), *args],
        capture_output=True,
        text=True,
        env=env,
    )


def test_script_is_syntactically_valid():
    assert subprocess.run(["bash", "-n", str(HELPER)]).returncode == 0


def test_ping_succeeds(root):
    assert run(root, "true").returncode == 0


def test_mkdir_inside_root(root):
    result = run(root, "mkdir", "-p", str(root / "home" / "new"))
    assert result.returncode == 0
    assert (root / "home" / "new").is_dir()


def test_ls_lists_snapshots(root):
    (root / "home" / "2026-09-05_10-00-00").mkdir()
    result = run(root, "ls", "-1", str(root / "home"))
    assert result.returncode == 0
    assert "2026-09-05_10-00-00" in result.stdout


def test_mkdir_outside_root_is_refused(root, tmp_path):
    escape = tmp_path / "evil"
    result = run(root, "mkdir", "-p", str(escape))
    assert result.returncode != 0
    assert "outside backup root" in result.stderr
    assert not escape.exists()


def test_traversal_outside_root_is_refused(root, tmp_path):
    result = run(root, "mkdir", "-p", str(root / ".." / ".." / "evil"))
    assert result.returncode != 0
    assert not (tmp_path.parent / "evil").exists()


def test_unsupported_verb_is_refused(root):
    result = run(root, "bash", "-c", "echo pwned")
    assert result.returncode != 0
    assert "unsupported verb" in result.stderr
    assert "pwned" not in result.stdout


def test_rm_is_confined_to_transfer_directories(root):
    result = run(root, "rm", "-rf", str(root / "home"))
    assert result.returncode != 0
    assert "transfer directory" in result.stderr
    assert (root / "home").is_dir()


def test_rm_inside_transfer_is_allowed(root):
    junk = root / "home" / "transfer" / "junk"
    junk.write_text("leftover")
    assert run(root, "rm", "-rf", str(junk)).returncode == 0
    assert not junk.exists()


# ---- SSH_ORIGINAL_COMMAND parsing ---------------------------------------
#
# When the key is locked with command="...", the requested command arrives in
# this variable. Evaluating it with `eval` would hand an attacker a root shell.


@pytest.mark.parametrize(
    "payload",
    [
        "ls -1 {home}; touch {marker}",
        "ls -1 $(touch {marker})",
        "ls -1 `touch {marker}`",
        "ls -1 /x | touch {marker}",
        "ls -1 /x && touch {marker}",
        "ls -1 /x > {marker}",
    ],
)
def test_command_injection_is_blocked(root, tmp_path, payload):
    marker = tmp_path / "pwned"
    command = payload.format(home=root / "home", marker=marker)
    result = run(root, ssh_command=command)
    assert result.returncode != 0
    assert not marker.exists(), f"injection succeeded via: {command}"


def test_quoted_path_with_spaces_is_one_argument(root):
    target = root / "home" / "my dir"
    target.mkdir()
    (target / "file.txt").write_text("x")
    result = run(root, ssh_command=f"ls -1 '{target}'")
    assert result.returncode == 0
    assert "file.txt" in result.stdout


def test_unquoted_command_still_works(root):
    result = run(root, ssh_command=f"ls -1 {root / 'home'}")
    assert result.returncode == 0
    assert "transfer" in result.stdout


def test_unbalanced_quote_is_refused(root):
    result = run(root, ssh_command="ls -1 '/unterminated")
    assert result.returncode != 0
    assert "unbalanced quote" in result.stderr


def test_btrfs_command_form_is_mapped(root):
    """The daemon sends real btrfs command lines; unknown ones are refused."""
    result = run(root, "btrfs", "filesystem", "show")
    assert result.returncode != 0
    assert "unsupported btrfs subcommand" in result.stderr


def test_btrfs_subvolume_action_allowlist(root):
    result = run(root, "btrfs", "subvolume", "sync", str(root / "home"))
    assert result.returncode != 0
    assert "unsupported btrfs subvolume action" in result.stderr


def test_receive_zstd_reports_missing_zstd(root):
    # Run with PATH pointing only to bash's directory so zstd cannot be found,
    # but bash itself can still be re-exec'd if needed.
    env = dict(
        os.environ,
        BTRFS_REMOTE_BACKUP_ROOT=str(root),
        PATH="/usr/bin:/bin",
    )
    # Pick a PATH that definitely does not contain zstd: /nonexistent.
    # We need sh in PATH for pipe handling, but not zstd.
    import shutil as _shutil
    if _shutil.which("zstd", path=env["PATH"]) is not None:
        # zstd is actually in /usr/bin; point PATH somewhere empty of it.
        env["PATH"] = ""
    # Use absolute bash path so an empty PATH still works.
    result = subprocess.run(
        ["/usr/bin/bash", str(HELPER), "receive-zstd", str(root / "home" / "transfer")],
        capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL,
    )
    assert result.returncode != 0
    assert "zstd is not installed" in result.stderr


def test_receive_zstd_via_ssh_original_command(root):
    """Regression guard: the receive-zstd verb must be invocable through
    SSH_ORIGINAL_COMMAND without triggering the shell-metacharacter filter.
    """
    cmd = f"receive-zstd {root / 'home' / 'transfer'}"
    # We don't require zstd on the test host; if zstd is absent the helper
    # exits non-zero *after* argument parsing, which is what we care about.
    result = run(root, ssh_command=cmd)
    # Must not be rejected by the metacharacter guard (which prints
    # "refusing command with shell metacharacters").
    assert "refusing command with shell metacharacters" not in result.stderr


def test_receive_zstd_refuses_pipes_in_ssh_command(root):
    cmd = "receive-zstd /x | touch /tmp/pwn"
    result = run(root, ssh_command=cmd)
    assert result.returncode != 0
    assert "refusing command with shell metacharacters" in result.stderr
