"""Protocol and confinement tests for the fixed-root receiver.

The receiver is intentionally a dependency-free shell program. These tests run
an isolated copy with a fake ``btrfs`` binary so protocol framing, path checks,
and transaction postconditions are exercised without a Btrfs filesystem.
"""

from __future__ import annotations

import io
import os
import re
import subprocess
import tarfile
from pathlib import Path

from btrfs_remote_backup.core.remote import EXPECTED_HELPER_VERSION

HELPER = Path(__file__).resolve().parents[2] / "remote" / "btrfs-remote-backup-helper"


FAKE_BTRFS = r'''#!/usr/bin/env bash
set -euo pipefail
case "$1 ${2:-}" in
  "filesystem usage")
    # The real layout with -b: tab-aligned keys, raw byte counts, and Used
    # repeated per profile.  FAKE_USAGE_OUTPUT replaces it, FAKE_USAGE_FAIL
    # fails the -b call only (HELLO's own check runs without -b).
    if [[ "${3:-}" == "-b" && -n "${FAKE_USAGE_FAIL:-}" ]]; then exit 1; fi
    if [[ -n "${FAKE_USAGE_OUTPUT:-}" ]]; then printf '%b' "$FAKE_USAGE_OUTPUT"; exit 0; fi
    printf 'Overall:\n'
    printf '    Device size:\t\t\t   1000000\n'
    printf '    Device allocated:\t\t    500000\n'
    printf '    Used:\t\t\t    400000\n'
    printf '    Free (estimated):\t\t    600000\t(min: 350000)\n'
    printf '    Data ratio:\t\t\t      1.00\n\n'
    printf 'Data,single: Size:300000, Used:123 (0.04%%)\n'
    printf '   /dev/loop0\t   300000\n\n'
    printf 'Metadata,DUP: Size:200000, Used:99 (0.05%%)\n'
    ;;
  "subvolume show")
    path="${@: -1}"
    # Mirror the real layout: the path, then tab-indented, tab-aligned fields.
    printf '%s\n' "${path#/}"
    printf '\tName: \t\t\t%s\n' "$(basename -- "$path")"
    printf '\tUUID: \t\t\tlocal-uuid\n'
    printf '\tParent UUID: \t\t-\n'
    printf '\tReceived UUID: \t\tsource-uuid\n'
    # FAKE_WRITABLE names a path reported as a writable subvolume.
    if [[ "$path" == "${FAKE_WRITABLE:-}" ]]; then
      printf '\tFlags: \t\t\t-\n'
    else
      printf '\tFlags: \t\t\treadonly\n'
    fi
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
    version = result.stdout.decode().splitlines()[0].split("\t")[-1].strip()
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
            link = tools / tool.name
            # A dangling link in PATH is no tool; and exists() follows links, so
            # it would not see one created for the same name in an earlier
            # directory (/usr/bin and /bin are the same place).
            if tool.name != "zstd" and os.path.exists(tool) and not os.path.lexists(link):
                link.symlink_to(tool)
    (tools / "zstd").write_text("not executable\n")
    (tools / "zstd").chmod(0o644)
    result = run_helper(script, dict(env, PATH=str(tools)), b"BRB/1\tHELLO\n", "--stdio")
    assert result.returncode == 0, result.stderr
    assert result.stdout.split(b"\t")[3] == b"-"


# ---- single files: LIST and ARCHIVE ------------------------------------------

SNAP = "2026-09-05_11-00-00"


def path_field(relative: str) -> bytes:
    from btrfs_remote_backup.core.protocol import encode_path

    return encode_path(relative).encode()


def files_request(operation: str, relative: str, *, snapshot: str = SNAP) -> bytes:
    return b"\t".join(
        [b"BRB/1", operation.encode(), b"home", snapshot.encode(), path_field(relative)]
    ) + b"\n"


def snapshot_tree(tmp_path: Path) -> Path:
    snapshot = tmp_path / "root" / "home" / SNAP
    (snapshot / "docs" / "deep").mkdir(parents=True)
    (snapshot / "docs" / "readme.txt").write_text("hello\n")
    (snapshot / "docs" / "odd\nname\twith tab").write_text("odd\n")
    (snapshot / "abs-link").symlink_to("/etc")
    (snapshot / "inner-link").symlink_to("docs")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_text("host secret\n")
    (snapshot / "out-link").symlink_to(outside)
    return snapshot


def listing(result) -> dict[str, str]:
    from btrfs_remote_backup.core.protocol import parse_listing, parse_message

    messages = [parse_message(line) for line in result.stdout.decode().splitlines()]
    assert messages[-1].kind == "END", result.stdout
    entries = parse_listing([m.fields[0] for m in messages if m.kind == "DATA"])
    return {entry.name: entry.kind for entry in entries}


def archive_members(result) -> dict[str, tarfile.TarInfo]:
    header, _, stream = result.stdout.partition(b"\n")
    assert header == b"BRB/1\tOK\tARCHIVE", result.stdout[:200]
    with tarfile.open(fileobj=io.BytesIO(stream)) as archive:
        return {member.name: member for member in archive.getmembers()}


def test_list_returns_every_name_encoded(tmp_path):
    script, env = isolated_helper(tmp_path)
    snapshot_tree(tmp_path)
    root = run_helper(script, env, files_request("LIST", ""), "--stdio")
    assert root.returncode == 0, root.stderr
    assert listing(root) == {"docs": "d", "abs-link": "l", "inner-link": "l", "out-link": "l"}
    docs = run_helper(script, env, files_request("LIST", "docs"), "--stdio")
    assert listing(docs) == {"deep": "d", "readme.txt": "f", "odd\nname\twith tab": "f"}
    # A symlink to a directory inside the snapshot may be followed.
    through = run_helper(script, env, files_request("LIST", "inner-link"), "--stdio")
    assert listing(through) == listing(docs)
    empty = run_helper(script, env, files_request("LIST", "docs/deep"), "--stdio")
    assert listing(empty) == {}


def test_archive_streams_one_path_with_its_tree(tmp_path):
    script, env = isolated_helper(tmp_path)
    snapshot_tree(tmp_path)
    result = run_helper(script, env, files_request("ARCHIVE", "docs"), "--stdio")
    assert result.returncode == 0, result.stderr
    members = archive_members(result)
    assert set(members) >= {"./docs", "./docs/readme.txt", "./docs/odd\nname\twith tab"}
    single = run_helper(script, env, files_request("ARCHIVE", "docs/readme.txt"), "--stdio")
    assert set(archive_members(single)) == {"./readme.txt"}
    # The selected item itself is archived as it is: a link stays a link.
    link = archive_members(run_helper(script, env, files_request("ARCHIVE", "abs-link"), "--stdio"))
    assert link["./abs-link"].issym() and link["./abs-link"].linkname == "/etc"


def test_long_paths_fit_a_path_field(tmp_path):
    # A token is at most 255 bytes; an encoded path may be much longer.
    script, env = isolated_helper(tmp_path)
    snapshot = snapshot_tree(tmp_path)
    deep = Path(*["a-directory-name"] * 20)
    (snapshot / deep).mkdir(parents=True)
    (snapshot / deep / "file").write_text("deep\n")
    assert len(path_field(str(deep))) > 255
    result = run_helper(script, env, files_request("LIST", str(deep)), "--stdio")
    assert listing(result) == {"file": "f"}


def test_files_requests_cannot_leave_the_snapshot(tmp_path):
    # Attack test: the snapshot's content comes from the client, and the path
    # is the client's choice -- neither may reach the backup host's files.
    import base64

    script, env = isolated_helper(tmp_path)
    snapshot_tree(tmp_path)
    escapes = [
        ("LIST", path_field("out-link")),
        ("LIST", path_field("abs-link")),
        ("LIST", path_field("out-link/secret")),
        ("ARCHIVE", path_field("out-link/secret")),
        ("ARCHIVE", path_field("abs-link/passwd")),
        ("LIST", base64.urlsafe_b64encode(b"../../outside").rstrip(b"=")),
        ("ARCHIVE", base64.urlsafe_b64encode(b"../../outside/secret").rstrip(b"=")),
    ]
    for operation, field in escapes:
        frame = b"\t".join([b"BRB/1", operation.encode(), b"home", SNAP.encode(), field])
        result = run_helper(script, env, frame + b"\n", "--stdio")
        assert result.returncode != 0, (operation, field)
        assert result.stdout.startswith(b"BRB/1\tERROR\t"), (operation, field)
        assert b"host secret" not in result.stdout
    # Archiving the link itself is fine: it is a link entry, not its target.
    link = run_helper(script, env, files_request("ARCHIVE", "out-link"), "--stdio")
    assert link.returncode == 0, link.stderr
    members = archive_members(link)
    assert list(members) == ["./out-link"] and members["./out-link"].issym()
    assert b"host secret" not in link.stdout


def test_files_requests_refuse_malformed_paths(tmp_path):
    import base64

    script, env = isolated_helper(tmp_path)
    snapshot_tree(tmp_path)

    def raw(value: bytes) -> bytes:
        return base64.urlsafe_b64encode(value).rstrip(b"=")

    for field in (
        raw(b"/etc"),             # absolute
        raw(b"docs/../.."),       # dot-dot
        raw(b"docs//readme.txt"),  # empty component
        raw(b"./docs"),           # dot
        raw(b"docs/"),            # trailing slash
        b"a",                     # not base64
        b"bad+chars",             # standard alphabet, not a token
        b"A" * 6000,              # longer than PATH_MAX
    ):
        for operation in (b"LIST", b"ARCHIVE"):
            frame = b"\t".join([b"BRB/1", operation, b"home", SNAP.encode(), field]) + b"\n"
            result = run_helper(script, env, frame, "--stdio")
            assert result.returncode != 0, (operation, field[:40])
            assert result.stdout.startswith(b"BRB/1\tERROR\t"), (operation, field[:40])


def test_files_requests_read_only_finished_read_only_snapshots(tmp_path):
    # incoming/ is written by a concurrent RECEIVE the same key controls, so
    # a checked path there could be swapped for a symlink before it is read.
    script, env = isolated_helper(tmp_path)
    snapshot = snapshot_tree(tmp_path)
    incoming = tmp_path / "root" / "home" / "incoming"
    (incoming / "docs").mkdir(parents=True)
    other = tmp_path / "root" / "home" / "planted"
    (other / "docs").mkdir(parents=True)
    for name in ("incoming", "planted", "..", "2026-09-05_11-00-01"):
        for operation in ("LIST", "ARCHIVE"):
            result = run_helper(
                script, env, files_request(operation, "docs", snapshot=name), "--stdio"
            )
            assert result.returncode != 0, (operation, name)
            assert result.stdout.startswith(b"BRB/1\tERROR\t"), (operation, name)
    writable = dict(env, FAKE_WRITABLE=str(snapshot))
    for operation in ("LIST", "ARCHIVE"):
        result = run_helper(script, writable, files_request(operation, "docs"), "--stdio")
        assert result.returncode != 0
        assert b"not read-only" in result.stderr


def test_archive_needs_a_path_and_a_real_entry(tmp_path):
    script, env = isolated_helper(tmp_path)
    snapshot_tree(tmp_path)
    for relative in ("", "docs/missing.txt"):
        result = run_helper(script, env, files_request("ARCHIVE", relative), "--stdio")
        assert result.returncode != 0, relative
        assert result.stdout.startswith(b"BRB/1\tERROR\t")
    not_dir = run_helper(script, env, files_request("LIST", "docs/readme.txt"), "--stdio")
    assert b"not a directory" in not_dir.stderr


# ---- SPACE: df of the backup root after every line-based response ----------

SPACE_LINE = b"BRB/1\tSPACE\t1000000\t400000\t600000"


def test_single_line_responses_are_followed_by_space(tmp_path):
    script, env = isolated_helper(tmp_path)
    (tmp_path / "root" / "home" / "2026-09-05_11-00-00").mkdir(parents=True)
    for request, first in (
        (b"BRB/1\tHELLO\n", b"BRB/1\tHELLO\t1\t"),
        (b"BRB/1\tPREPARE\thome\n", b"BRB/1\tOK\tPREPARED"),
        (b"BRB/1\tSTAT\thome\t2026-09-05_11-00-00\n", b"BRB/1\tSTAT\t"),
        (b"BRB/1\tRECOVER\thome\n", b"BRB/1\tOK\tRECOVERED"),
        (b"BRB/1\tSET_RETENTION\t1\t2\t3\t4\t5\t6\n", b"BRB/1\tOK\tRETENTION_SET"),
        (b"BRB/1\tPRUNE\thome\n", b"BRB/1\tOK\tPRUNED"),
    ):
        result = run_helper(script, env, request, "--stdio")
        assert result.returncode == 0, (request, result.stderr)
        # The response line stays first, as clients before 1.4.0 require.
        assert result.stdout.splitlines() == [result.stdout.splitlines()[0], SPACE_LINE]
        assert result.stdout.startswith(first), request


def test_list_responses_carry_space_just_before_end(tmp_path):
    script, env = isolated_helper(tmp_path)
    snapshot_tree(tmp_path)
    for request in (b"BRB/1\tINVENTORY\thome\n", b"BRB/1\tINVENTORY\tnone\n",
                    files_request("LIST", "docs")):
        result = run_helper(script, env, request, "--stdio")
        assert result.returncode == 0, (request, result.stderr)
        # END stays last, as clients before 1.4.0 require.
        assert result.stdout.splitlines()[-2:] == [SPACE_LINE, b"BRB/1\tEND"], request
        assert result.stdout.count(b"\tSPACE\t") == 1


def test_streams_and_refusals_carry_no_space(tmp_path):
    script, env = isolated_helper(tmp_path)
    snapshot_tree(tmp_path)
    send = run_helper(script, env, b"BRB/1\tSEND\thome\t2026-09-05_11-00-00\n", "--stdio")
    assert send.stdout == b"BTRFS-STREAM"
    archive = run_helper(script, env, files_request("ARCHIVE", "docs"), "--stdio")
    assert b"SPACE" not in archive.stdout.partition(b"\n")[0]
    assert archive.stdout.startswith(b"BRB/1\tOK\tARCHIVE\n")
    refused = run_helper(script, env, b"BRB/1\tPREPARE\t..\n", "--stdio")
    assert refused.stdout.startswith(b"BRB/1\tERROR\t")
    assert b"SPACE" not in refused.stdout


def test_a_failing_or_odd_usage_never_fails_the_operation(tmp_path):
    script, env = isolated_helper(tmp_path)
    for extra in (
        {"FAKE_USAGE_FAIL": "1"},
        {"FAKE_USAGE_OUTPUT": "Overall:\\n Device size: 12\\n Used: abc\\n Free (estimated): 7\\n"},
        {"FAKE_USAGE_OUTPUT": "Overall:\\n Device size: 12\\n Used: 7\\n"},
        {"FAKE_USAGE_OUTPUT": "Overall:\\n Device size: 1;id\\n Used: 2\\n Free (estimated): 3\\n"},
    ):
        result = run_helper(script, dict(env, **extra), b"BRB/1\tPREPARE\thome\n", "--stdio")
        assert result.returncode == 0, (extra, result.stderr)
        assert result.stdout == b"BRB/1\tOK\tPREPARED\n", extra


def test_receiver_and_client_read_the_same_usage_figures(tmp_path):
    # The receiver's awk and core/space.py parse the same real output alike.
    from test_space import USAGE

    from btrfs_remote_backup.core.space import parse_filesystem_usage

    script, env = isolated_helper(tmp_path)
    env["FAKE_USAGE_OUTPUT"] = USAGE
    result = run_helper(script, env, b"BRB/1\tPREPARE\thome\n", "--stdio")
    assert result.returncode == 0, result.stderr
    space = result.stdout.splitlines()[1].decode().split("\t")
    assert space[:2] == ["BRB/1", "SPACE"]
    assert tuple(int(value) for value in space[2:]) == parse_filesystem_usage(USAGE)
