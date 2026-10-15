"""S2: the backup key and the receiver as a privilege boundary (attack tests).

Everything here uses the real backup key against the real sshd, sudo rule and
receiver, so the forced command, the key options and the receiver's own
checks are tested together.
"""

from __future__ import annotations

import base64
import os
import socket
import subprocess
import time
from pathlib import Path

import pytest
from remote_deploy import ADMIN, ADMIN_KEY, BACKUP_USER, RECEIVER_CONF, ssh_receiver
from systemtest_lib import run, subvolume_paths, wait_for

pytestmark = pytest.mark.systemtest

HELLO = b"BRB/1\tHELLO\n"


def error_text(result) -> str:
    """The decoded detail of a ``BRB/1 ERROR <b64>`` response."""
    for line in result.stdout.decode(errors="replace").splitlines():
        fields = line.split("\t")
        if fields[:2] == ["BRB/1", "ERROR"] and len(fields) > 2:
            token = fields[2]
            return base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode()
    return ""


def assert_refused(result, detail: str | None = None) -> None:
    assert result.returncode != 0, result.stdout
    assert b"\tERROR\t" in result.stdout, (result.stdout, result.stderr)
    if detail is not None:
        assert detail in error_text(result), error_text(result)


def test_hello_through_the_forced_key(deployed_remote):
    result = ssh_receiver(deployed_remote, HELLO)
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith(b"BRB/1\tHELLO\t1\t")


def test_hello_reports_the_backup_filesystem_space(deployed_remote):
    # Real df on the real Btrfs root, through sudo and the forced key.
    result = ssh_receiver(deployed_remote, HELLO)
    lines = result.stdout.decode().splitlines()
    assert lines[0].startswith("BRB/1\tHELLO\t"), lines
    fields = lines[1].split("\t")
    assert fields[:2] == ["BRB/1", "SPACE"], lines
    size, used, avail = (int(value) for value in fields[2:])
    assert size > 0 and 0 <= used <= size and 0 < avail <= size


@pytest.mark.parametrize(
    "command",
    [
        ["/bin/sh", "-c", "id"],
        ["id"],
        ["sudo", "-n", "/bin/sh"],
        ["/usr/local/libexec/btrfs-remote-backup-receiver", "--prune"],
        ["btrfs", "subvolume", "list", "/"],
    ],
)
def test_forced_key_has_no_shell(deployed_remote, command):
    result = ssh_receiver(deployed_remote, HELLO, command=command)
    assert b"uid=" not in result.stdout
    assert_refused(result, "remote commands are not accepted")


def test_original_command_rejected_before_reading_the_protocol(deployed_remote):
    # Even a well-formed request is ignored when a remote command was asked for.
    result = ssh_receiver(deployed_remote, HELLO, command=["anything"])
    assert_refused(result, "remote commands are not accepted")
    assert b"\tHELLO\t" not in result.stdout


def test_no_tty(deployed_remote):
    result = ssh_receiver(deployed_remote, HELLO, "-tt")
    assert b"PTY allocation request failed" in result.stderr or b"pty" in result.stderr.lower()
    assert b"uid=" not in result.stdout


def _session(key: Path, user: str, *extra: str, command: list[str] | None = None):
    """A long-lived SSH session (stdin kept open) for observing side effects."""
    argv = [
        "ssh", "-T", "-p", "22", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
        "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
        "-i", str(key), *extra, f"{user}@localhost", *(command or []),
    ]
    return subprocess.Popen(
        argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )


def _banner_through(port: int) -> bytes:
    """What a connection through a forwarded port receives (an sshd banner if open)."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
            conn.settimeout(5)
            return conn.recv(64)
    except OSError:
        return b""


@pytest.mark.parametrize("kind", ["local", "remote"])
def test_no_port_forwarding(deployed_remote, kind):
    port = 15022 if kind == "local" else 15023
    forward = (
        ["-L", f"127.0.0.1:{port}:127.0.0.1:22"] if kind == "local"
        else ["-R", f"127.0.0.1:{port}:127.0.0.1:22"]
    )
    common = ["-N", "-o", "ExitOnForwardFailure=yes", *forward]

    # Positive control: the unrestricted administrator key can forward.
    control = _session(ADMIN_KEY, ADMIN, *common)
    try:
        banner = wait_for(lambda: _banner_through(port), timeout=20, what="forwarded port")
        assert banner.startswith(b"SSH-2.0-")
    finally:
        control.kill()
        control.wait()

    probe = _session(deployed_remote.key, BACKUP_USER, *common)
    try:
        time.sleep(2)
        if kind == "remote":
            # sshd refuses the listener; the client gives up.
            assert probe.wait(timeout=20) != 0
        assert not _banner_through(port).startswith(b"SSH-2.0-")
    finally:
        probe.kill()
        probe.wait()


def _agent_sockets() -> set[Path]:
    return set(Path("/tmp").glob("ssh-*/agent.*"))


def test_no_agent_forwarding(deployed_remote, tmp_path):
    sock = tmp_path / "agent.sock"
    agent = subprocess.Popen(["ssh-agent", "-D", "-a", str(sock)])
    try:
        wait_for(sock.exists, timeout=10, what="ssh-agent socket")
        os.environ["SSH_AUTH_SOCK"] = str(sock)
        before = _agent_sockets()
        # Positive control: sshd creates a forwarded agent socket for the
        # unrestricted administrator.
        control = _session(ADMIN_KEY, ADMIN, "-A", command=["sleep", "5"])
        try:
            wait_for(lambda: _agent_sockets() - before, timeout=10, what="forwarded agent")
        finally:
            control.kill()
            control.wait()
        # The backup key: the receiver waits for its frame, the session stays
        # open, and no agent socket appears.
        before = _agent_sockets()
        probe = _session(deployed_remote.key, BACKUP_USER, "-A")
        try:
            time.sleep(3)
            assert probe.poll() is None, "the receiver session ended early"
            assert _agent_sockets() - before == set()
        finally:
            probe.kill()
            probe.wait()
    finally:
        os.environ.pop("SSH_AUTH_SOCK", None)
        agent.kill()
        agent.wait()


INVALID_FRAMES = [
    b"BRB/1\tPREPARE\t..\n",
    b"BRB/1\tPREPARE\t.\n",
    b"BRB/1\tPREPARE\t../../../../var/tmp/brb-canary\n",
    b"BRB/1\tPREPARE\t/var/tmp/brb-canary\n",
    b"BRB/1\tPREPARE\tfoo;touch /var/tmp/brb-canary\n",
    b"BRB/1\tPREPARE\tfoo$(touch /var/tmp/brb-canary)\n",
    b"BRB/1\tPREPARE\tfoo bar\n",
    b"BRB/1\tPREPARE\tfoo\tbar\n",
    b"BRB/1\tSTAT\tfoo\t../../etc\n",
    b"BRB/1\tSEND\tfoo\t../../../etc/shadow\n",
    b"BRB/1\tRECEIVE\tfoo\t2026-01-01_00-00-00\tuuid\tsh -c id\n",
    b"BRB/1\tRECEIVE\tfoo\t..\tuuid\tnone\n",
    b"BRB/1\tPRUNE\tfoo\t/\n",
    b"BRB/1\tPRUNE\t..\n",
    b"BRB/1\tSET_RETENTION\t1\t2\t3\t4\t5\t-6\n",
    b"BRB/1\tSET_RETENTION\t1\t2\t3\t4\t5\t6;touch /var/tmp/brb-canary\n",
    b"BRB/1\tEXEC\t/bin/sh\n",
    b"BRB/2\tHELLO\n",
    b"HELLO\n",
    b"BRB/1\tPREPARE\t" + b"a" * 70_000 + b"\n",
]


@pytest.mark.parametrize("frame", INVALID_FRAMES, ids=range(len(INVALID_FRAMES)))
def test_invalid_tokens_rejected(deployed_remote, frame):
    canary = Path("/var/tmp/brb-canary")
    before = set(p.name for p in deployed_remote.root.iterdir())
    result = ssh_receiver(deployed_remote, frame)
    assert_refused(result)
    assert not canary.exists()
    after = set(p.name for p in deployed_remote.root.iterdir())
    assert after == before, after - before
    assert not Path("/var/tmp/brb-canary").exists()


def test_receiver_refuses_unsafe_config(deployed_remote, preserve):
    preserve(RECEIVER_CONF)
    for owner, mode, detail in [
        ("root:root", 0o664, "writable by non-root"),
        ("root:root", 0o646, "writable by non-root"),
        (f"{BACKUP_USER}:root", 0o644, "not root-owned"),
        (f"root:{BACKUP_USER}", 0o644, "not root-owned"),
    ]:
        run(["chown", owner, RECEIVER_CONF])
        RECEIVER_CONF.chmod(mode)
        assert_refused(ssh_receiver(deployed_remote, HELLO), detail)
    run(["chown", "root:root", RECEIVER_CONF])
    RECEIVER_CONF.chmod(0o644)
    assert ssh_receiver(deployed_remote, HELLO).returncode == 0


def test_receiver_root_comes_only_from_its_config(deployed_remote, tmp_path):
    # The client cannot redirect the receiver: sudo resets the environment and
    # no frame field carries a path.
    decoy = Path("/var/tmp/brb-decoy-root")
    decoy.mkdir(exist_ok=True)
    result = ssh_receiver(
        deployed_remote,
        b"BRB/1\tPREPARE\tenv-probe\n",
        "-o", f"SetEnv=BACKUP_ROOT={decoy} CONFIG_FILE={tmp_path}/receiver.conf",
    )
    assert result.returncode == 0, result.stdout
    assert (deployed_remote.root / "env-probe" / "incoming").is_dir()
    assert list(decoy.iterdir()) == []


def test_prune_accepts_no_path(remote_env, deployed_remote):
    # Two sources; pruning one never touches the other, and PRUNE takes no
    # deletion target: extra fields are refused outright.
    result = remote_env.backup()
    assert result.ok, result.message
    victim = f"{remote_env.name}/{result.snapshot_name}"
    for frame in (
        f"BRB/1\tPRUNE\t{remote_env.name}\t{result.snapshot_name}\n",
        f"BRB/1\tPRUNE\t{victim}\n",
        f"BRB/1\tPRUNE\t{remote_env.name}\t..\n",
    ):
        assert_refused(ssh_receiver(deployed_remote, frame.encode()))
    paths = subvolume_paths(deployed_remote.fs)
    assert f"btrfs-remote-backup/{victim}" in paths
    # PRUNE of another source name leaves this one alone.
    other = ssh_receiver(deployed_remote, b"BRB/1\tPRUNE\tsome-other-source\n")
    assert other.returncode == 0
    assert remote_env.dest_names() == [result.snapshot_name]


def test_send_serves_only_final_snapshots(remote_env, deployed_remote):
    result = remote_env.backup()
    assert result.ok, result.message
    for frame in (
        f"BRB/1\tSEND\t{remote_env.name}\tincoming\n",
        f"BRB/1\tSEND\t{remote_env.name}\t2099-01-01_00-00-00\n",
        "BRB/1\tSEND\tetc\tshadow\n",
    ):
        refused = ssh_receiver(deployed_remote, frame.encode())
        assert refused.returncode != 0
        assert b"root:" not in refused.stdout
