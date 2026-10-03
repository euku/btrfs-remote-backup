import sys

from btrfs_remote_backup.core.runner import Runner
from btrfs_remote_backup.core.transfer import (
    build_pipeline,
    render_pipeline,
    run_pipeline,
)

SEND = ["btrfs", "send", "-p", "/snaps/home/a", "/snaps/home/b"]
RECEIVE_LOCAL = ["btrfs", "receive", "/mnt/backup/home/transfer"]
RECEIVE_SSH = ["ssh", "-p", "22022", "host", "sudo -n btrfs receive /d/transfer"]


def test_plain_pipeline_has_two_stages():
    stages = build_pipeline(SEND, RECEIVE_LOCAL, compression="none", remote=False)
    assert stages == [SEND, RECEIVE_LOCAL]


def test_auto_compression_is_off_for_local(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    stages = build_pipeline(SEND, RECEIVE_LOCAL, compression="auto", remote=False)
    assert all("zstd" not in stage[0] for stage in stages)


def test_auto_compression_is_on_for_remote(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    stages = build_pipeline(SEND, RECEIVE_SSH, compression="auto", remote=True)
    assert stages[1][0] == "zstd"
    # Decompression happens on the far end, inside the ssh command.
    assert stages[-1][0] == "ssh"
    assert stages[-1][-1].startswith("zstd -d -c | ")


def test_compression_skipped_when_zstd_missing(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)
    stages = build_pipeline(SEND, RECEIVE_SSH, compression="zstd", remote=True)
    assert len(stages) == 2


def test_bandwidth_limit_inserts_pv(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    stages = build_pipeline(
        SEND, RECEIVE_LOCAL, compression="none", bandwidth_limit_kbps=2048, remote=False
    )
    assert ["pv", "-q", "-L", "2048k"] in stages


def test_local_decompression_wraps_in_sh(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    stages = build_pipeline(SEND, RECEIVE_LOCAL, compression="zstd", remote=False)
    assert stages[-1][0] == "sh"
    assert "zstd -d -c | btrfs receive" in stages[-1][-1]


def test_callable_receiver_provides_compressed_argv(monkeypatch):
    """Destination backends that know how to safely decompress expose it
    via a callable that returns the right argv for each case."""
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    calls: list[bool] = []

    def receive(compressed: bool) -> list[str]:
        calls.append(compressed)
        return ["ssh", "host", "receive-zstd" if compressed else "receive"]

    stages = build_pipeline(SEND, receive, compression="zstd", remote=True)
    assert calls == [True]
    assert stages[-1][-1] == "receive-zstd"


def test_callable_receiver_uncompressed(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)
    calls: list[bool] = []

    def receive(compressed: bool) -> list[str]:
        calls.append(compressed)
        return ["ssh", "host", "receive"]

    stages = build_pipeline(SEND, receive, compression="zstd", remote=True)
    assert calls == [False]
    assert stages[-1][-1] == "receive"


def test_auto_compression_uses_callable_result(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    stages = build_pipeline(
        SEND,
        lambda compressed: ["ssh", "host", "recv-z" if compressed else "recv"],
        compression="auto",
        remote=True,
    )
    assert stages[1][0] == "zstd"
    assert stages[-1][-1] == "recv-z"


def test_compression_disabled_when_receiver_cannot_decompress(monkeypatch):
    """Regression guard: when a remote helper doesn't know receive-zstd we must
    NOT add zstd to the pipeline, otherwise the transfer fails with
    'unsupported verb'."""
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    stages = build_pipeline(
        SEND,
        lambda compressed: ["ssh", "host", "recv-z" if compressed else "recv"],
        compression="zstd",
        remote=True,
        receiver_supports_zstd=False,
    )
    assert all(stage[0] != "zstd" for stage in stages)
    assert stages[-1][-1] == "recv"


def test_render_pipeline():
    rendered = render_pipeline([["a", "b c"], ["d"]])
    assert rendered == "a 'b c' | d"


def test_dry_run_executes_nothing(tmp_path):
    marker = tmp_path / "created"
    stages = [["touch", str(marker)], ["cat"]]
    result = run_pipeline(stages, Runner(dry_run=True))
    assert result.ok
    assert not marker.exists()


def test_successful_pipeline_reports_both_ends():
    stages = [
        [sys.executable, "-c", "print('hello')"],
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
    ]
    result = run_pipeline(stages, Runner())
    assert result.ok
    assert result.send_returncode == 0
    assert result.receive_returncode == 0


def test_failing_sender_is_distinguishable():
    stages = [
        [sys.executable, "-c", "import sys; sys.stderr.write('send boom'); sys.exit(3)"],
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
    ]
    result = run_pipeline(stages, Runner())
    assert not result.ok
    assert result.send_returncode == 3
    assert result.receive_returncode == 0
    assert "send boom" in result.send_stderr


def test_failing_receiver_is_distinguishable():
    stages = [
        [sys.executable, "-c", "print('data')"],
        [sys.executable, "-c", "import sys; sys.stderr.write('recv boom'); sys.exit(4)"],
    ]
    result = run_pipeline(stages, Runner())
    assert not result.ok
    assert result.receive_returncode == 4
    assert "recv boom" in result.receive_stderr
