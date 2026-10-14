"""BRB/1 framing and stream-wrapper contracts."""

from __future__ import annotations

import subprocess

import pytest

from btrfs_remote_backup.core.protocol import (
    ProtocolError,
    decode_text,
    encode_text,
    frame,
    parse_frame,
    parse_message,
    prefix_argv,
    request_argv,
)


def test_frame_is_tab_delimited_and_validated():
    assert frame("HELLO") == "BRB/1\tHELLO"
    assert frame("STAT", "home", "2026-01-01_00-00-00") == (
        "BRB/1\tSTAT\thome\t2026-01-01_00-00-00"
    )
    with pytest.raises(ProtocolError):
        frame("STAT", "../../outside")
    with pytest.raises(ProtocolError):
        frame("STAT", "contains whitespace")


def test_parse_frame_rejects_wrong_version_and_oversized_input():
    with pytest.raises(ProtocolError):
        parse_frame("BRB/2\tHELLO")
    with pytest.raises(ProtocolError):
        parse_frame("BRB/1\tHELLO\t" + "x" * 70000)


def test_diagnostic_encoding_round_trips_arbitrary_text():
    text = "receiver failed: /mnt/a path; retry"
    assert decode_text(encode_text(text)) == text
    assert decode_text("-") == ""


def test_parse_message_has_structured_fields():
    message = parse_message("BRB/1\tSNAPSHOT\thome\tuuid\treceived")
    assert message.kind == "SNAPSHOT"
    assert message.fields == ("home", "uuid", "received")


def test_prefix_wrapper_writes_frame_before_binary_stdin():
    argv = prefix_argv("BRB/1\tRECEIVE\thome\tsnapshot\tuuid\tnone")
    result = subprocess.run(
        argv,
        input=b"binary-stream",
        stdout=subprocess.PIPE,
        check=True,
    )
    assert result.stdout == b"BRB/1\tRECEIVE\thome\tsnapshot\tuuid\tnone\nbinary-stream"


def test_request_wrapper_only_accepts_ssh_argv():
    header = "BRB/1\tSEND\thome\tsnapshot"
    argv = request_argv(header, ["ssh", "-T", "backup.example"])
    assert argv[-4:] == ["--", "ssh", "-T", "backup.example"]
    with pytest.raises(ProtocolError):
        request_argv(header, ["sh", "-c", "ssh backup.example"])


# ---- single files: path fields, listings, the fetch wrapper -----------------


def test_snapshot_paths_are_normalized_and_cannot_climb():
    from btrfs_remote_backup.core.protocol import normalize_snapshot_path

    assert normalize_snapshot_path("") == ""
    assert normalize_snapshot_path("/") == ""
    assert normalize_snapshot_path("/docs//./a b/") == "docs/a b"
    for escape in ("..", "docs/../..", "/../etc"):
        with pytest.raises(ProtocolError, match="escapes"):
            normalize_snapshot_path(escape)


def test_path_fields_are_tokens_for_any_name():
    import base64

    from btrfs_remote_backup.core.protocol import TOKEN_CHARS, encode_path

    assert encode_path("") == "-"
    name = "odd\nname\twith tab/../and ünïcode"
    field = encode_path(name)
    assert set(field) <= TOKEN_CHARS and "=" not in field
    assert base64.urlsafe_b64decode(field + "=" * (-len(field) % 4)).decode() == name
    with pytest.raises(ProtocolError, match="too long"):
        encode_path("a" * 4097)


def test_listing_round_trip_and_rejects_garbage():
    import base64

    from btrfs_remote_backup.core.protocol import parse_listing

    raw = b"d\t40\t1700000000.5\tdocs\0f\t3\t1700000001.0\tname\twith tab\0l\t4\t1.0\tlink\0"
    data = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    entries = parse_listing([data[:10], data[10:]])
    assert [(e.name, e.kind, e.size, e.is_dir) for e in entries] == [
        ("docs", "d", 40, True), ("name\twith tab", "f", 3, False), ("link", "l", 4, False),
    ]
    assert entries[0].mtime == 1700000000.5
    for bad in (b"d\t1\tdocs\0", b"f\tx\t1\tname\0", b"f\t1\t1\ta/b\0"):
        with pytest.raises(ProtocolError):
            parse_listing([base64.urlsafe_b64encode(bad).decode()])


def fake_ssh(tmp_path, monkeypatch, output: bytes, code: int = 0):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    payload = tmp_path / "payload"
    payload.write_bytes(output)
    ssh = bin_dir / "ssh"
    ssh.write_text(
        f'#!/usr/bin/env bash\ncat > "{tmp_path / "request"}"\n'
        f'cat "{payload}"\necho "remote noise" >&2\nexit {code}\n'
    )
    ssh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")


def test_fetch_wrapper_passes_only_the_stream_after_ok(tmp_path, monkeypatch):
    from btrfs_remote_backup.core.protocol import fetch_argv

    fake_ssh(tmp_path, monkeypatch, b"BRB/1\tOK\tARCHIVE\n\x00binary\nstream")
    header = frame("ARCHIVE", "home", "2026-09-05_11-00-00", "ZG9jcw")
    result = subprocess.run(fetch_argv(header, ["ssh", "host"], "ARCHIVE"),
                            capture_output=True, check=False)
    assert result.returncode == 0
    assert result.stdout == b"\x00binary\nstream"
    assert b"remote noise" in result.stderr
    assert (tmp_path / "request").read_text() == header + "\n"


def test_fetch_wrapper_turns_an_error_frame_into_a_failure(tmp_path, monkeypatch):
    from btrfs_remote_backup.core.protocol import fetch_argv

    fake_ssh(tmp_path, monkeypatch,
             b"BRB/1\tERROR\t" + encode_text("path escapes the snapshot").encode() + b"\n", 1)
    header = frame("ARCHIVE", "home", "2026-09-05_11-00-00", "ZG9jcw")
    result = subprocess.run(fetch_argv(header, ["ssh", "host"], "ARCHIVE"),
                            capture_output=True, check=False)
    assert result.returncode == 1
    assert result.stdout == b""
    assert b"receiver: path escapes the snapshot" in result.stderr


def test_fetch_wrapper_refuses_a_stream_without_acknowledgement(tmp_path, monkeypatch):
    from btrfs_remote_backup.core.protocol import fetch_argv

    fake_ssh(tmp_path, monkeypatch, b"tar data without a response line")
    header = frame("ARCHIVE", "home", "2026-09-05_11-00-00", "ZG9jcw")
    result = subprocess.run(fetch_argv(header, ["ssh", "host"], "ARCHIVE"),
                            capture_output=True, check=False)
    assert result.returncode == 1 and result.stdout == b""
    with pytest.raises(ProtocolError):
        fetch_argv(header, ["sh", "-c", "evil"], "ARCHIVE")
