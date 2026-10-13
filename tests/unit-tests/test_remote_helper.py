"""Protocol and confinement tests for the fixed-root receiver.

The receiver is intentionally a dependency-free shell program. These tests run
an isolated copy with a fake ``btrfs`` binary so protocol framing, path checks,
and transaction postconditions are exercised without a Btrfs filesystem.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from btrfs_remote_backup.core.remote import EXPECTED_HELPER_VERSION

HELPER = Path(__file__).resolve().parents[2] / "remote" / "btrfs-remote-backup-helper"


FAKE_BTRFS = r'''#!/usr/bin/env bash
set -euo pipefail
case "$1 ${2:-}" in
  "filesystem usage") exit 0 ;;
  "subvolume show")
    path="${@: -1}"
    # Mirror the real layout: the path, then tab-indented, tab-aligned fields.
    printf '%s\n' "${path#/}"
    printf '\tName: \t\t\t%s\n' "$(basename -- "$path")"
    printf '\tUUID: \t\t\tlocal-uuid\n'
    printf '\tParent UUID: \t\t-\n'
    printf '\tReceived UUID: \t\tsource-uuid\n'
    ;;
  "subvolume snapshot")
    target="${@: -1}"
    mkdir -p -- "$target"
    ;;
  "subvolume delete")
    rm -rf -- "${@: -1}"
    ;;
  "receive --")
    target="$3"
    cat >/dev/null
    mkdir -p -- "$target/2026-09-05_11-00-00"
    ;;
  "send --")
    printf 'BTRFS-STREAM'
    ;;
  *) echo "unexpected fake btrfs invocation: $*" >&2; exit 91 ;;
esac
'''


def isolated_helper(
    tmp_path: Path, *, keep_mode_check: bool = False
) -> tuple[Path, dict[str, str]]:
    root = tmp_path / "root"
    root.mkdir()
    config_dir = tmp_path / "etc"
    config_dir.mkdir()
    (config_dir / "receiver.conf").write_text(
        f"protocol=1\nroot={root}\nretention_file={config_dir / 'retention.conf'}\n"
    )
    (config_dir / "retention.conf").write_text(
        "keep_all_hours=24\nkeep_hourly=48\nkeep_daily=14\n"
        "keep_weekly=8\nkeep_monthly=12\nkeep_yearly=3\n"
    )
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake = fake_bin / "btrfs"
    fake.write_text(FAKE_BTRFS)
    fake.chmod(0o755)
    # Never write to the real journal; record what the receiver logged instead.
    # The fake is hostile: it writes to stdout and drains stdin, so a missing
    # redirect in the receiver corrupts the protocol stream in the tests.
    fake_logger = fake_bin / "logger"
    fake_logger.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{tmp_path / "journal.log"}"\n'
        "printf 'LOGGER-LEAK\\n'\n"
        f'cat >> "{tmp_path / "logger-stdin.log"}"\n'
    )
    fake_logger.chmod(0o755)
    script = tmp_path / "receiver"
    text = HELPER.read_text()
    text = text.replace(
        'CONFIG_FILE="/etc/btrfs-remote-backup/receiver.conf"',
        f'CONFIG_FILE="{config_dir / "receiver.conf"}"',
    )
    # The isolated test copy runs as the unprivileged test account; production
    # setup and the real receiver still require EUID 0 and root-owned config.
    text = text.replace('    [[ $EUID -eq 0 ]] || fail "receiver must run as root"\n', "")
    ownership_check = (
        '    [[ "$config_uid" == "0" && "$config_gid" == "0" ]] '
        '|| fail "receiver configuration is not root-owned"\n'
    )
    mode_check = (
        '    [[ "$config_mode" =~ ^[0-7]+$ && $((8#$config_mode & 8#022)) -eq 0 ]] \\\n'
        '        || fail "receiver configuration is writable by non-root"\n'
    )
    assert ownership_check + mode_check in text
    text = text.replace(ownership_check, "")
    if not keep_mode_check:
        text = text.replace(mode_check, "")
    script.write_text(text)
    script.chmod(0o755)
    env = dict(os.environ, PATH=f"{fake_bin}:{os.environ.get('PATH', '')}")
    return script, env


def test_config_mode_check_accepts_installer_mode_and_rejects_writable(tmp_path):
    script, env = isolated_helper(tmp_path, keep_mode_check=True)
    config = tmp_path / "etc" / "receiver.conf"
    hello = b"BRB/1\tHELLO\n"
    # setup-remote.sh writes receiver.conf as 0644; read access is fine.
    config.chmod(0o644)
    assert run_helper(script, env, hello, "--stdio").returncode == 0
    for mode in (0o664, 0o646):
        config.chmod(mode)
        result = run_helper(script, env, hello, "--stdio")
        assert result.returncode != 0
        assert b"writable by non-root" in result.stdout + result.stderr


def run_helper(script: Path, env: dict[str, str], payload: bytes, *args: str):
    return subprocess.run(
        [str(script), *args],
        input=payload,
        capture_output=True,
        env=env,
        check=False,
    )


def test_hello_is_versioned_and_reports_capabilities(tmp_path):
    script, env = isolated_helper(tmp_path)
    result = run_helper(script, env, b"BRB/1\tHELLO\n", "--stdio")
    assert result.returncode == 0
    assert result.stdout.startswith(b"BRB/1\tHELLO\t1\t")


def test_hello_reports_helper_version(tmp_path):
    script, env = isolated_helper(tmp_path)
    result = run_helper(script, env, b"BRB/1\tHELLO\n", "--stdio")
    version = result.stdout.decode().split("\t")[-1].strip()
    assert re.fullmatch(r"\d+\.\d+\.\d+", version)
    assert version == EXPECTED_HELPER_VERSION
    assert run_helper(script, env, b"", "--version").stdout.decode().strip() == version


def test_uninstall_script_is_valid_bash():
    path = Path(__file__).resolve().parents[2] / "remote" / "uninstall-remote.sh"
    assert subprocess.run(["bash", "-n", str(path)]).returncode == 0


def test_nonempty_ssh_original_command_is_refused(tmp_path):
    script, env = isolated_helper(tmp_path)
    env["SSH_ORIGINAL_COMMAND"] = "btrfs receive /tmp/evil"
    result = run_helper(script, env, b"BRB/1\tHELLO\n", "--stdio")
    assert result.returncode != 0
    assert b"ERROR" in result.stdout


def test_malformed_and_unknown_operations_are_refused(tmp_path):
    script, env = isolated_helper(tmp_path)
    malformed = run_helper(script, env, b"not-a-frame\n", "--stdio")
    unknown = run_helper(script, env, b"BRB/1\tRM\tfoo\n", "--stdio")
    assert malformed.returncode != 0
    assert unknown.returncode != 0
    assert b"ERROR" in malformed.stdout
    assert b"ERROR" in unknown.stdout


def test_invalid_source_and_snapshot_tokens_cannot_escape_root(tmp_path):
    script, env = isolated_helper(tmp_path)
    for frame in (
        b"BRB/1\tPREPARE\t../outside\n",
        b"BRB/1\tPREPARE\tfoo/bar\n",
        b"BRB/1\tSTAT\tfoo\t../../etc\n",
    ):
        result = run_helper(script, env, frame, "--stdio")
        assert result.returncode != 0
        assert not (tmp_path / "outside").exists()


def test_inventory_emits_only_verified_final_subvolumes(tmp_path):
    script, env = isolated_helper(tmp_path)
    source = tmp_path / "root" / "home"
    source.mkdir()
    (source / "2026-09-05_11-00-00").mkdir()
    (source / "incoming").mkdir()
    (source / "not-a-snapshot").mkdir()
    result = run_helper(script, env, b"BRB/1\tINVENTORY\thome\n", "--stdio")
    assert result.returncode == 0
    # The UUIDs come from the tab-indented `subvolume show` output; a parser
    # that misses them drops the snapshot and every incremental needs a full send.
    assert b"SNAPSHOT\t2026-09-05_11-00-00\tlocal-uuid\tsource-uuid\n" in result.stdout
    assert b"incoming" not in result.stdout
    assert b"not-a-snapshot" not in result.stdout
    assert result.stdout.rstrip().endswith(b"BRB/1\tEND")


def test_receive_is_transactional_and_checks_received_uuid(tmp_path):
    script, env = isolated_helper(tmp_path)
    payload = b"BRB/1\tRECEIVE\thome\t2026-09-05_11-00-00\tsource-uuid\tnone\n" + b"stream"
    result = run_helper(script, env, payload, "--stdio")
    assert result.returncode == 0, result.stderr.decode()
    final = tmp_path / "root" / "home" / "2026-09-05_11-00-00"
    assert final.is_dir()
    assert not (tmp_path / "root" / "home" / "incoming" / final.name).exists()
    assert b"RECEIVED" in result.stdout


def test_receive_rejects_uuid_collision(tmp_path):
    script, env = isolated_helper(tmp_path)
    final = tmp_path / "root" / "home" / "2026-09-05_11-00-00"
    final.mkdir(parents=True)
    # The fake reports a different received UUID for this collision.
    fake = next(path for path in (tmp_path / "bin").iterdir() if path.name == "btrfs")
    fake.write_text(
        FAKE_BTRFS.replace("Received UUID: \\t\\tsource-uuid", "Received UUID: \\t\\tother-uuid")
    )
    payload = b"BRB/1\tRECEIVE\thome\t2026-09-05_11-00-00\tsource-uuid\tnone\n"
    result = run_helper(script, env, payload, "--stdio")
    assert result.returncode != 0
    assert b"ERROR" in result.stdout


def test_send_returns_only_binary_stream(tmp_path):
    script, env = isolated_helper(tmp_path)
    snapshot = tmp_path / "root" / "home" / "2026-09-05_11-00-00"
    snapshot.mkdir(parents=True)
    result = run_helper(
        script,
        env,
        b"BRB/1\tSEND\thome\t2026-09-05_11-00-00\n",
        "--stdio",
    )
    assert result.returncode == 0
    assert result.stdout == b"BTRFS-STREAM"


def test_set_retention_writes_policy_and_prune_never_accepts_paths(tmp_path):
    script, env = isolated_helper(tmp_path)
    result = run_helper(
        script,
        env,
        b"BRB/1\tSET_RETENTION\t1\t2\t3\t4\t5\t6\n",
        "--stdio",
    )
    assert result.returncode == 0
    retention = (tmp_path / "etc" / "retention.conf").read_text()
    assert "keep_daily=3" in retention

    bad = run_helper(script, env, b"BRB/1\tPRUNE\t../../etc\n", "--stdio")
    assert bad.returncode != 0
    assert not (tmp_path / "etc" / "retention.conf" / "evil").exists()


def journal_lines(tmp_path: Path) -> list[str]:
    log_file = tmp_path / "journal.log"
    return log_file.read_text().splitlines() if log_file.exists() else []


def test_receive_is_logged_without_touching_the_protocol_stream(tmp_path):
    script, env = isolated_helper(tmp_path)
    payload = b"BRB/1\tRECEIVE\thome\t2026-09-05_11-00-00\tsource-uuid\tnone\n" + b"stream"
    result = run_helper(script, env, payload, "--stdio")
    assert result.returncode == 0, result.stderr
    # stdout carries only the protocol response; logger output never leaks in,
    # and logger never consumed any of the btrfs stream on stdin.
    assert result.stdout == b"BRB/1\tOK\tRECEIVED\t2026-09-05_11-00-00\n"
    assert (tmp_path / "logger-stdin.log").read_bytes() == b""
    lines = journal_lines(tmp_path)
    assert any(
        "-t btrfs-remote-backup-receiver" in line
        and "received snapshot 2026-09-05_11-00-00" in line
        for line in lines
    )


def test_retention_change_and_refusals_are_logged(tmp_path):
    script, env = isolated_helper(tmp_path)
    ok = run_helper(script, env, b"BRB/1\tSET_RETENTION\t1\t2\t3\t4\t5\t6\n", "--stdio")
    assert ok.returncode == 0
    refused = run_helper(script, env, b"BRB/1\tPREPARE\t../etc\n", "--stdio")
    assert refused.returncode != 0
    lines = journal_lines(tmp_path)
    assert any("retention set: keep_all_hours=1" in line for line in lines)
    assert any("user.err" in line and "invalid protocol field" in line for line in lines)


def test_receiver_works_without_logger(tmp_path):
    script, env = isolated_helper(tmp_path)
    (tmp_path / "bin" / "logger").unlink()
    only_fakes = tmp_path / "only"
    only_fakes.mkdir()
    for tool in ("bash", "awk", "stat", "realpath", "mkdir", "chmod", "base64", "tr",
                 "env", "dirname", "basename", "cat", "rm"):
        found = subprocess.run(["bash", "-c", f"command -v {tool}"], capture_output=True,
                               text=True, check=False).stdout.strip()
        if found.startswith("/"):
            (only_fakes / tool).symlink_to(found)
    env["PATH"] = f"{tmp_path / 'bin'}:{only_fakes}"
    result = run_helper(script, env, b"BRB/1\tHELLO\n", "--stdio")
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith(b"BRB/1\tHELLO\t1\t")


def test_send_stream_stays_binary_clean_while_logging(tmp_path):
    script, env = isolated_helper(tmp_path)
    (tmp_path / "root" / "home" / "2026-09-05_11-00-00").mkdir(parents=True)
    result = run_helper(script, env, b"BRB/1\tSEND\thome\t2026-09-05_11-00-00\n", "--stdio")
    assert result.returncode == 0, result.stderr
    assert result.stdout == b"BTRFS-STREAM"
    assert any("sending snapshot 2026-09-05_11-00-00" in line for line in journal_lines(tmp_path))


def test_every_refusal_is_answered_with_an_error_frame(tmp_path):
    # Regression (system test S2 test_invalid_tokens_rejected): a token check
    # inside a command substitution ended only that subshell, so the client got
    # no ERROR frame -- just a non-zero exit and a stderr line.
    script, env = isolated_helper(tmp_path)
    for frame in (
        b"BRB/1\tPREPARE\t..\n",
        b"BRB/1\tPREPARE\tfoo;id\n",
        b"BRB/1\tSTAT\thome\t../../etc\n",
        b"BRB/1\tINVENTORY\t.\n",
        b"BRB/1\tPRUNE\t..\n",
        b"BRB/1\tPREPARE\t" + b"a" * 256 + b"\n",
    ):
        result = run_helper(script, env, frame, "--stdio")
        assert result.returncode != 0, frame
        assert result.stdout.startswith(b"BRB/1\tERROR\t"), (frame, result.stdout)
    assert list((tmp_path / "root").iterdir()) == []


def test_overlong_frame_is_refused(tmp_path):
    script, env = isolated_helper(tmp_path)
    result = run_helper(script, env, b"BRB/1\tPREPARE\t" + b"a" * 70_000 + b"\n", "--stdio")
    assert result.returncode != 0
    assert result.stdout.startswith(b"BRB/1\tERROR\t")
    assert b"protocol frame too long" in result.stderr
    assert list((tmp_path / "root").iterdir()) == []


def test_prune_never_deletes_the_newest_snapshot(tmp_path):
    # Regression (system test S2 test_remote_retention_keeps_the_newest_snapshot):
    # a policy that keeps nothing, or a prune timer running while the client
    # was offline for longer than the policy covers, deleted every snapshot.
    script, env = isolated_helper(tmp_path)
    (tmp_path / "etc" / "retention.conf").write_text(
        "keep_all_hours=0\nkeep_hourly=0\nkeep_daily=0\n"
        "keep_weekly=0\nkeep_monthly=0\nkeep_yearly=0\n"
    )
    source = tmp_path / "root" / "home"
    for name in ("2020-01-01_00-00-00", "2020-01-02_00-00-00", "2020-01-03_00-00-00"):
        (source / name).mkdir(parents=True)
    result = run_helper(script, env, b"BRB/1\tPRUNE\thome\n", "--stdio")
    assert result.returncode == 0, result.stderr
    assert sorted(p.name for p in source.iterdir()) == ["2020-01-03_00-00-00"]


def test_hello_does_not_advertise_an_unusable_zstd(tmp_path):
    # `command -v` also reports a file that is not executable.
    script, env = isolated_helper(tmp_path)
    tools = tmp_path / "tools"
    tools.mkdir()
    for directory in env["PATH"].split(":"):
        if not Path(directory).is_dir():
            continue
        for tool in Path(directory).iterdir():
            if tool.name != "zstd" and not (tools / tool.name).exists():
                (tools / tool.name).symlink_to(tool)
    (tools / "zstd").write_text("not executable\n")
    (tools / "zstd").chmod(0o644)
    result = run_helper(script, dict(env, PATH=str(tools)), b"BRB/1\tHELLO\n", "--stdio")
    assert result.returncode == 0, result.stderr
    assert result.stdout.split(b"\t")[3] == b"-"
