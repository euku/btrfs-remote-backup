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
