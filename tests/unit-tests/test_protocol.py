"""BRB/1 framing and stream-wrapper contracts."""

from __future__ import annotations

import subprocess
import sys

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
