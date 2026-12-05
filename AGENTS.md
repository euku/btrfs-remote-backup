# AGENTS.md

Guidance for coding agents working in this repository. Read this first, then
`README.md` (user-facing behaviour). `tests/SYSTEM-TESTS.md` describes the
end-to-end suite (run in a disposable VM) and says what belongs there rather
than in the unit tests.

## What this project is

`btrfs-remote-backup` is a Time-Machine-style backup tool for Linux/KDE Plasma.
It takes read-only Btrfs snapshots and ships them with `btrfs send | btrfs
receive` to a remote host over SSH or to a locally attached Btrfs disk, then
thins old snapshots with tiered retention.

Parts:

- **Root daemon** (`btrfs-remote-backup-daemon`) — the only owner of backup
  jobs. Owns `io.github.euku.BtrfsRemoteBackup1` on the **system** D-Bus, authorizes
  callers with polkit, runs one job at a time under `flock`, keeps history in
  SQLite.
- **systemd timer** — `btrfs-remote-backup.timer` → oneshot
  `btrfs-remote-backup.service` → `btrfs-remote-backup-daemon --trigger`, which
  asks the daemon over D-Bus to run. It is not a second backup engine.
- **CLI** (`btrfs-remote-backup`) — full feature parity, for servers/scripting.
- **GUI** (PyQt6, optional extra) — tray applet, setup wizard, remote setup
  wizard, settings, restore browser, status window, Dolphin service menu.
- **Remote receiver** (`remote/btrfs-remote-backup-helper`, bash) — installed on
  the backup host as `/usr/local/libexec/btrfs-remote-backup-receiver`, reached
  only via a forced SSH key + `sudo -n … --stdio`. Speaks the `BRB/1` protocol.

## Environment and commands

- Python ≥ 3.11 (`target-version = py311`); CI runs 3.12, 3.13, 3.14. A local
  venv exists at `.venv/` (Python 3.13) with the package installed editable.
- Runtime dependency: `dbus-fast`. GUI extra: `PyQt6`, `qasync`. Dev extra:
  `pytest`, `pytest-asyncio`, `ruff`.

```bash
pip install -e '.[dev]'          # or '.[dev,gui]'
.venv/bin/pytest                 # unit tests (~450, ~2 s); testpaths = tests/unit-tests
.venv/bin/pytest -k retention    # subset
.venv/bin/ruff check .           # line length 100; rules E,F,W,I,UP,B
bash -n remote/btrfs-remote-backup-helper install.sh
shellcheck -S warning remote/btrfs-remote-backup-helper install.sh   # may not be installed locally
python -m btrfs_remote_backup.cli --help                             # run the CLI from source
tests/systemtests/run-vm.sh [s1 s2 s3 s4] [--gui] [-k EXPR]          # system tests, in a QEMU VM
```

The system tests need QEMU, `qemu-utils`, `dosfstools`, `mtools` and access to
`/dev/kvm` on the host; `run-vm.sh` never uses `sudo` and the tests refuse to
run outside the VM. A run of S1–S4 takes about four minutes once the image is
cached (`build/systemtest/`). Run them when you change anything that talks to
the kernel, btrfs-progs, OpenSSH, systemd, D-Bus or polkit.

CI (`.github/workflows/unit-tests.yml`, every push on every branch) runs the
unit tests, `ruff check .`, and `bash -n` + `shellcheck -S warning` on the
remote helper and `install.sh`. Keep all three green.

Never run `install.sh`, `remote/setup-remote.sh`, `sudo`, `btrfs`, `systemctl`
or anything that touches real filesystems, the system bus or remote hosts
unless the user explicitly asks. Unit tests need none of that.

## Repository layout

```text
src/btrfs_remote_backup/
  cli/main.py             CLI (argparse); D-Bus client for daemon operations, plus setup/check/config
  cli/__main__.py         `python -m btrfs_remote_backup.cli`
  config.py               TOML schema, validation, atomic writer (config version 2)
  state.py                SQLite run history + snapshot inventory (an index, not the source of truth)
  job.py                  one backup run: preflight → snapshot → transfer → finalize → retention, with rollback
  errors.py               exception hierarchy (CommandError, RemoteError, …)
  i18n.py                 gettext wrapper `_()`, `N_()`, `Translatable`, language resolution
  journal.py              native journald handler, per-component setup_logging, audit()/audited()
  core/
    runner.py             ALL subprocess execution goes through Runner (argv lists, dry-run aware)
    btrfs.py              local btrfs commands + `subvolume show` parsing
    snapshots.py          timestamp snapshot naming
    parents.py            incremental parent selection by UUID ↔ received_uuid
    transfer.py           send/receive pipeline, compression, bandwidth limit, per-stage errors
    estimate.py           send stream size from `btrfs send --no-data`, for share done / remaining time
    diskio.py             bytes really written to a local destination disk (cgroup io.stat / sysfs)
    space.py              destination space (btrfs filesystem usage, receiver SPACE frames), cached for status
    protocol.py           BRB/1 framing (client side)
    remote.py             Local and SSH destination backends; helper-version checks
    remote_provision.py   one-shot remote setup over an administrator SSH account
    retention.py          pure tiered retention policy
    lock.py               flock run lock
    setup.py              setup wizard orchestration, guessed defaults, config_to_dict
    setup_memory.py       remembers last remote-setup values in ~/.config/btrfs-remote-backup/
    setup_validation.py   field validation shared by CLI and GUI wizards
    sysd.py               systemd helpers
  daemon/
    main.py               entry point (`--trigger`, `--oneshot`), bus loss → exit for systemd restart
    manager.py            job manager: one job at a time, cancel, pause, state transitions
    api.py                daemon logic behind D-Bus (testable in-process)
    dbus_service.py       thin dbus-fast interface over api.py
    authz.py              polkit checks (actions: backup-now, restore, configure)
    scheduler.py          OnCalendar drop-ins, AC/network/metered conditions
    notify.py             desktop notifications
  gui/                    PyQt6 views; Qt-free logic in presenter.py, wizard_presenter.py, format_* helpers
    auth_helper.py        pkexec-launched privileged helper with a fixed verb allow-list and 5-min cache
  restore/                file/subvolume restore and bare-metal bootstrap
remote/
  btrfs-remote-backup-helper   the receiver (bash, runs as root on the backup host)
  setup-remote.sh              installs receiver, account, sudoers, forced key, prune timer
  uninstall-remote.sh          copied into the backup account's home by setup
data/                     systemd units, D-Bus policy, polkit policy, desktop/autostart, notifyrc,
                          Dolphin service menu, Plasma plasmoid, config.example.toml
po/                       gettext catalogue (.pot, de.po, compiled de .mo), extract_pot.py, compile_mo.py
debian/                   Debian/Ubuntu source package (dh + pybuild): btrfs-remote-backup, -gui
packaging/rpm/            RPM spec (Fedora), same split; packaging/README.md: OBS
install.sh                source install / --uninstall (root)
tests/unit-tests/         hermetic unit tests (the only implemented suite)
tests/systemtests/        end-to-end tiers S1–S5 run in a disposable VM (tests/SYSTEM-TESTS.md)
docs/bare-metal-restore.md
```

The repo file `remote/btrfs-remote-backup-helper` is installed under the
`…-receiver` name, and the remote prune timer is created by `setup-remote.sh`
(there is no prune unit in `data/systemd/`).

## Architectural rules (do not break these)

1. **The daemon is the single job owner.** CLI, tray, GUI and timer are
   clients. Do not add a second code path that snapshots, sends, or prunes
   outside `job.py`/the daemon manager. The tray never runs `ssh`, `btrfs` or
   `sudo` itself.
2. **No shell.** Every subprocess is an argv list through `core.runner.Runner`.
   Never use `shell=True`, string-built pipelines, or interpolate user paths
   into commands. Remote access sends **no remote command**; it opens the
   forced receiver and speaks `BRB/1` on stdin/stdout.
3. **The remote receiver is a privilege boundary.** It accepts only validated
   tokens (`[A-Za-z0-9._:-]+`, no `.`/`..`), builds every path below the root
   from root-owned `/etc/btrfs-remote-backup/receiver.conf`, rejects a
   non-empty `SSH_ORIGINAL_COMMAND`, and refuses configs that are not
   root-owned or are group/other-writable. Never let the client choose a root,
   a btrfs verb, or a deletion target. The one exception for paths: `LIST` and
   `ARCHIVE` take a read-only path *inside* a finished, read-only snapshot,
   which the receiver resolves and confines itself (see Remote protocol).
4. **Protocol lockstep.** The wire format in `core/protocol.py`/`core/remote.py`
   and `remote/btrfs-remote-backup-helper` must change together. On any
   significant helper change bump `HELPER_VERSION` in the helper (semver:
   PATCH fix, MINOR compatible addition, MAJOR breaking) **and**
   `EXPECTED_HELPER_VERSION` in `core/remote.py`; raise
   `MINIMUM_HELPER_VERSION` only for critical/breaking changes (below it the
   client refuses to back up).
5. **Parents are matched by UUID**, local identity ↔ remote `received_uuid`.
   The identity is the local `UUID`, or the `received_uuid` of a snapshot that
   was brought back from the destination (what `btrfs send -p` names); only the
   snapshot of the current run always goes by its own `UUID`.
   Directory names are opaque labels; never select a parent by name or time.
6. **A full send is never implicit.** `behaviour.allow_full_send`
   (`ask | always | never`) gates it; otherwise report `NEEDS_FULL`.
7. **Finalization must preserve `received_uuid`**: receive into `incoming/`,
   re-snapshot read-only into place, delete the incoming copy, then verify the
   UUID. A rename would lose it and silently break all future incrementals.
8. **Send and receive failures are distinct stages** in errors and history.
   Deleting is always the last step; the snapshot just created is never a
   retention candidate.
9. **Retention and parent selection are pure functions**; inject `now`
   instead of reading the clock.
10. **Polkit is the local authorization boundary**: backup for active
    sessions; restore and configuration changes need admin. New D-Bus methods
    must go through `daemon/authz.py`, which asks polkit about the *caller*
    (its unique bus name, recorded per call by `dbus_service.remember_caller`)
    -- never about the daemon itself, which is root.

## Remote protocol (`BRB/1`)

The receiver is a versioned protocol endpoint, not a command helper. The client
(`core/protocol.py`, `SshDestination` in `core/remote.py`) opens
`ssh -T … user@host` **with no remote command**; the forced key starts
`sudo -n /usr/local/libexec/btrfs-remote-backup-receiver --stdio`. Each SSH
session carries exactly one request.

**Framing.** One request line on stdin: tab-separated fields, newline
terminated, at most 64 KiB, starting with `BRB/1` and the operation. Every
field is a token (`[A-Za-z0-9._:-]+`, never `.`/`..`), so a frame can carry no
whitespace or free text. The only path is the last field of `LIST`/`ARCHIVE`:
a path inside a snapshot as URL-safe base64 without padding (`-` for the
root), at most 4096 bytes decoded and exempt from the 255-byte token limit.
Responses use the same framing; error details
are URL-safe base64 in a single token (`BRB/1 ERROR <b64>`), and the receiver
exits non-zero.

| Request | Fields | Response | Notes |
|---|---|---|---|
| `HELLO` | — | `HELLO 1 <caps> <helper-version>` | checks the root is a usable Btrfs filesystem; `caps` is `zstd` or `-` |
| `PREPARE` | source | `OK PREPARED` | creates `<root>/<source>/incoming` (0700) |
| `INVENTORY` | source | `SNAPSHOT <name> <uuid> <received_uuid\|->`… `END` | final snapshots only; skips `incoming` and names that are not snapshot IDs |
| `STAT` | source, snapshot | `STAT <uuid> <received_uuid\|->` | |
| `RECOVER` | source | `OK RECOVERED` | deletes everything below `incoming/` (interrupted transfers only) |
| `RECEIVE` | source, snapshot, source UUID, `none\|zstd` | `OK RECEIVED <name>` or `OK ALREADY_COMPLETE <name>` | the raw (optionally zstd) send stream follows the header on stdin |
| `SEND` | source, snapshot | raw `btrfs send` stream | subvolume restore; no response line precedes the stream |
| `LIST` | source, snapshot, path | `DATA <b64>`… `END` | one directory; the DATA chunks are one base64 stream of `<type>\t<size>\t<mtime>\t<name>\0` records (`find -printf`) |
| `ARCHIVE` | source, snapshot, path | `OK ARCHIVE`, then a GNU tar stream | file restore; one file or folder (not the root) with owners, ACLs, xattrs, hardlinks and holes |
| `SET_RETENTION` | six non-negative integers | `OK RETENTION_SET` | writes `retention.conf` atomically, root-owned |
| `PRUNE` | source | `OK PRUNED` | applies the stored policy; takes no deletion target |

**Destination space** (since helper 1.4.0). Every line-based response also
carries `SPACE <size> <used> <avail>` (bytes: `Device size`, `Used` and
`Free (estimated)` of `btrfs filesystem usage -b` for the backup root, first
match of each key, i.e. the `Overall:` block):
right after the response line of `HELLO`, `PREPARE`, `STAT`, `RECOVER`,
`SET_RETENTION` and `PRUNE`, and just before the `END` of `INVENTORY` and
`LIST`. That placement keeps older clients working (`_ok()` needs the
response first, `LIST` needs `END` last). `RECEIVE` (its response goes to the
journal, not to a parser), `SEND`, `ARCHIVE` and `ERROR` carry none. A
failing command drops the frame, never the operation. `SshDestination._run_request`
parses it and writes the cache; `LocalDestination.refresh_space` runs the same
command through `Runner` (parsed by `core.space.parse_filesystem_usage`, kept
in step with the receiver's awk by a test) after check, listing, finalize and
prune (`core/space.py`, `destination-space.json`
beside the state database, keyed by a hash of the destination); the daemon
re-reads it on `GetStatus` when its mtime changes (`space_*` fields), and
`btrfs-remote-backup status` reads it directly.

**Receive transaction** (`RECEIVE`):

1. Validate all tokens and the compression mode.
2. If the final snapshot already exists with the expected `received_uuid`,
   answer `ALREADY_COMPLETE` and drain stdin. A lost response is therefore
   safe to retry. The same name with a different UUID is a hard error.
3. Remove a stale `incoming/<name>`, then `btrfs receive` into `incoming/`.
   The receive exit status is checked on its own (send and receive are
   distinct failure stages).
4. Verify that the incoming `received_uuid` equals the sender's UUID.
5. `btrfs subvolume snapshot -r incoming/<name> <name>`, delete the incoming
   copy, and verify the final `received_uuid` again (rule 7).

A snapshot is never listed by `INVENTORY` until all of this has succeeded.
An interrupted run leaves only `incoming/` debris, which the next run removes
with `RECOVER`. The local snapshot is removed only after remote finalization
succeeded and local retention no longer needs it as a parent.

**File access** (`LIST`, `ARCHIVE`, since helper 1.3.0). The snapshot must be
timestamp-named (never `incoming/`) and a read-only subvolume, so nothing can
change between the path check and the read. The decoded path is relative with
no empty, `.` or `..` component; its directory is resolved with `realpath` and
must stay inside the snapshot, since the snapshot's content (symlinks
included) comes from the client. The last component is archived as it is: a
symlink stays a symlink. Everything is decided in the main shell, so every
refusal is an ERROR frame. The client gates both on the `HELLO` version
(`FILE_ACCESS_HELPER_VERSION`), unpacks the tar into a private staging folder
beside the target, and moves or rsyncs it into place.

**Compression.** `auto` uses zstd when `HELLO` advertises it and falls back to
an uncompressed stream with a warning. The client never builds a remote
`zstd | btrfs receive` pipeline; the receiver chooses its own pipeline from the
mode token.

**Remote retention.** `SET_RETENTION` is sent before the first transfer and
whenever the policy changes. The receiver's prune (`PRUNE`, and the
`btrfs-remote-backup-prune` timer running `--prune` on the backup host) is a
deliberately conservative bash version of the policy. It considers only
timestamp-named snapshot directories below the fixed root, never touches
`incoming/` and never deletes a source's newest snapshot (the latest backup
and the next send parent), whatever the policy and however old it is.
`SET_RETENTION` goes out in each job's preflight, after `HELLO`, so an
unreachable destination fails that job and is recorded. The daemon still plans and reports retention with
`core/retention.py`.

**Versioning.** `HELLO` reports `HELPER_VERSION`; the client compares it with
`EXPECTED_HELPER_VERSION` (warns when older) and `MINIMUM_HELPER_VERSION`
(refuses to back up when older). See rule 4. Any new operation, field or
response kind is a protocol change on both sides.

## Security model

**Local machine.**

- The daemon runs as root because it snapshots and reads every source. Its
  unit is hardened (`NoNewPrivileges`, `ProtectSystem=strict`,
  `ProtectHome=no` with `/home` reopened only for file restores,
  `ReadOnlyPaths=/run/user`, `PrivateTmp`, `RestrictAddressFamilies`,
  `SystemCallFilter=@system-service`, a limited capability bounding set and
  explicit `ReadWritePaths`). Any new need must be granted there explicitly,
  and must still work with sources on separate filesystems and nested
  subvolumes.
- Users never get a setuid binary. Daemon operations are D-Bus calls checked by
  polkit (rule 10): backup and status for active sessions; restore and
  configuration changes need an administrator. Privileged GUI work goes through
  the pkexec `auth_helper` with its fixed verb allow-list.
- The SSH key and known-hosts file are root-owned under
  `/var/lib/btrfs-remote-backup/ssh/`. SSH runs with
  `StrictHostKeyChecking=yes`, `BatchMode=yes` and `IdentitiesOnly=yes`, so a
  changed host key stops the backup instead of being accepted.
- Subprocesses are argv lists through `Runner` (rule 2); no user-controlled
  value reaches a shell or `eval`.
- No restore overwrites live data without explicit confirmation; the default
  target is a new `Restored …` directory.

**Backup host** (set up by `remote/setup-remote.sh`):

- A dedicated `btrfs-backup` account whose `authorized_keys` entry is
  `command="/usr/bin/sudo -n /usr/local/libexec/btrfs-remote-backup-receiver --stdio",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty,no-user-rc`:
  no shell, TTY, port/agent/X11 forwarding or user rc files.
  `authorized_keys` is root-owned and group-readable by the account
  (0750 dir, 0640 file), so the account cannot replace its own key.
- The sudoers rule (`/etc/sudoers.d/btrfs-remote-backup`, checked with
  `visudo -c`) allows exactly `<receiver> --stdio` as root, nothing else. It
  keeps `SSH_ORIGINAL_COMMAND` (`Defaults!<receiver> env_keep`), because
  sudo's environment reset would otherwise hide a requested remote command
  from the receiver's check.
- The account neither owns nor can traverse the backup data (root, 0700). Only
  the receiver, running as root, reaches it.
- The receiver refuses to run unless it is root, `SSH_ORIGINAL_COMMAND` is
  empty, it was started as `--stdio` with no further arguments, and
  `/etc/btrfs-remote-backup/receiver.conf` is `root:root` and not group- or
  other-writable. The backup root comes only from that file: never from the
  environment, a rewritten script, or the client.
- Every path is built by the receiver from the fixed root plus validated
  tokens. All frame fields are validated in the main shell before dispatch (a
  check inside `$(…)` only ends the subshell and loses the ERROR frame);
  frames are at most 64 KiB, tokens at most 255 bytes. The client cannot name a btrfs verb or a deletion target, so
  the backup key cannot delete an arbitrary completed snapshot. The only path
  it can name is a read-only one inside a finished, read-only snapshot
  (`LIST`/`ARCHIVE`); that reveals nothing `SEND` does not, and a symlink out
  of the snapshot is refused.
- `setup-remote.sh` installs the receiver, its config and sudoers as
  `root:root` and not group/other-writable. Only the receiver checks its config
  at runtime; nothing yet audits the receiver, sudoers, `authorized_keys` or
  their parent directories for writability later (a planned `check` item).

**In transit and at rest.** SSH protects data in transit. A Btrfs send stream
is not encrypted, so use LUKS on the destination disk for data at rest.

Any change to these boundaries needs an attack test (see Testing conventions)
and, for the receiver, a version bump (rule 4).

## Implementation gotchas

- **dbus-fast replaces the body of `@method`-decorated functions**, so they
  cannot be called in-process. Put logic in `daemon/api.py`; keep
  `dbus_service.py` a thin marshalling layer. Its D-Bus signature annotations
  (`"s"`, `"as"`, `"a{ss}"`) are why ruff ignores F722/F821/N802 there.
- **dbus-fast is not thread-safe.** The backup runs in a worker thread; emit
  signals only on the event loop thread (`loop.call_soon_threadsafe`, see
  `dbus_service.py`). Emitting from the worker once dropped the bus name while
  the process kept running.
- If the daemon loses its bus connection it must exit non-zero so systemd
  restarts it.
- **dbus-fast does not pass the calling message to a method.** The bus message
  handler `dbus_service.remember_caller` records each call's sender in the
  `authz.CALLER` context variable before dispatch (an async method's task
  copies it). `PolkitAuthorizer` refuses when it is unset or polkit fails.
- The timer's service uses `--trigger` (ask the running daemon over D-Bus);
  `--oneshot` runs a standalone single backup in-process.
- **Qt-free presenters.** GUI logic that can be tested belongs in
  `gui/presenter.py`, `gui/wizard_presenter.py`, `core/setup_validation.py` or
  `format_*`/`sort_*` helpers; Qt classes stay thin views. Unit tests must not
  need a display or PyQt6.
- **Privileged GUI actions** go through `gui/auth_helper.py` (pkexec, fixed
  verbs: `write`, `systemctl`, `run` for read-only diagnostics, `chmod`,
  `verify`). Keep it an allow-list; never add a generic command verb.
- The runtime SSH key, known-hosts and config are root-owned. GUI code running
  as the user cannot read them directly; use the daemon or the auth helper.
- On the backup host, `authorized_keys` is root-owned but group-readable by the
  backup account (0750 dir / 0640 file) because sshd reads it as that user.
- SSH/SCP calls set a connect timeout; keep long-running network work off the
  GUI thread.
- Remote setup assets are located via `sys.prefix/share/btrfs-remote-backup`
  or `/usr/share/btrfs-remote-backup`. When adding a remote asset, ship it in
  **all** of `install.sh` and `[tool.setuptools.data-files]` in
  `pyproject.toml` (the packages pick it up from there).
- New systemd/D-Bus/polkit/desktop files must be added to `install.sh`
  (install **and** `--uninstall`), `debian/*.install` and the `%install`/`%files`
  sections of `packaging/rpm/btrfs-remote-backup.spec`
  (`tests/unit-tests/test_packaging.py` checks the packages). A version bump
  touches `pyproject.toml`, `src/btrfs_remote_backup/__init__.py`,
  `debian/changelog`, the spec and the applet's `metadata.json`; raise it
  right after each release tag (`packaging/README.md`).
- The daemon unit is hardened (`ProtectSystem=strict`, limited
  `ReadWritePaths` and capabilities). `ProtectHome=` is `no` on purpose: with
  `read-only`, a `ReadWritePaths=` entry for `/home` itself does not win, and
  file restores need to write there. New write locations need a
  matching `ReadWritePaths` entry.
- CLI exit codes are a contract: `0` ok, `1` backup failed, `2` lock held,
  `3` configuration error.
- i18n: every user-facing text (CLI output and `--help`, tray, windows,
  dialogs, notifications) is translated; English and German exist. The
  language is `language = "auto" | "en" | "de"` at the top of `config.toml`;
  `auto` follows the locale (`i18n.resolve_language`). Each entry point calls
  `setup_i18n(setting)` before producing output: the CLI pre-reads the config
  (asking the daemon when the file is root-only), the tray reads it from the
  daemon's `GetConfig`, the daemon's fallback notifications use
  `config.language`. Every code path that builds a config dict from scratch
  must carry `language`, or the next save drops it.
- **Logs stay English.** Never pass a `_()` result to a logger or `audited()`
  (`test_language.py` checks `log.*` calls). Three tools keep that apart:
  `_()` for text that is only displayed; `N_()` to mark a log format string
  or module-level constant (the CLI's console formatter translates log
  messages, the journal gets the original); and `i18n.Translatable` for
  exception/warning messages that are both logged and shown: `str()` is
  English, `i18n.localized(exc)` gives the translation, so GUI dialogs show
  `localized(exc)`, never `str(exc)`. Daemon-side errors (job, transfer,
  remote) and the remote receiver stay English; the tray parses some of them.
- Use `_("… {name}").format(name=…)`, never `_(f"…")`, and call `_()` at use
  time, never in module-level constants or dataclass defaults. Avoid `_` as a
  throwaway variable in functions that translate (ruff F823 catches it).
- When you add or change a translatable string, run `python3
  po/extract_pot.py`, add the German text to `po/de.po` (`python3
  po/extract_pot.py --check` lists what is missing) and run `python3
  po/compile_mo.py`. The `.pot` and compiled `.mo` are committed;
  `test_language.py`/`test_i18n.py` fail if a message is untranslated, a
  translation changes a placeholder, or the `.pot`/`.mo` is stale. The PO
  header must keep `charset=UTF-8`; without it gettext cannot decode `…` or
  umlauts. The `english_locale` autouse fixture runs every test in English;
  tests that select German call `setup_i18n("de")` and the fixture resets it.

## Logs (journalctl)

Every component logs to the systemd journal under its own
`SYSLOG_IDENTIFIER`. `journal.setup_logging()` writes to journald's native
socket. When stderr already is the journal (`JOURNAL_STREAM`, i.e. a systemd
service), it replaces the console handler; otherwise it runs alongside it. No
component writes a log file. On the machine where the components run:

| Component | Command |
|---|---|
| Daemon (system service) | `journalctl -u btrfs-remote-backup-daemon` (or `-t btrfs-remote-backup-daemon`) |
| Timer trigger | `journalctl -u btrfs-remote-backup.service` (or `-t btrfs-remote-backup-trigger`); timer itself: `systemctl list-timers btrfs-remote-backup.timer` |
| CLI | `journalctl -t btrfs-remote-backup` |
| Tray / GUI windows | `journalctl -t btrfs-remote-backup-tray` (`setup --gui` logs as `btrfs-remote-backup`) |
| pkexec auth helper (root) | `journalctl -t btrfs-remote-backup-auth-helper` |
| User actions (all of the above) | `journalctl MESSAGE_ID=6b1f2c3a9d7e4f8a8c5b0e2d4a7f9c13` |
| Receiver, on the backup host | `journalctl -t btrfs-remote-backup-receiver`; prune timer: `journalctl -u btrfs-remote-backup-prune.service`; install/uninstall: `-t btrfs-remote-backup-setup` |

- Useful flags: `-f` (follow), `-b` (this boot), `--since "1 hour ago"`,
  `-p warning` (warnings and worse), `-o verbose` (shows the structured fields
  `BRB_ACTION`, `BRB_OUTCOME`, `BRB_ACTOR`, `LOGGER`, `CODE_FILE`/`CODE_LINE`).
  Filter on a field directly, e.g. `journalctl BRB_ACTION=save-settings`.
- Use plain `journalctl` (no `--user`). Root processes (daemon, trigger, auth
  helper, `sudo` CLI) land in the system journal. Processes run as a user
  (tray, unprivileged CLI) land in that user's journal file, and plain
  `journalctl` merges both. Seeing everything needs root or membership in
  `systemd-journal` (or `adm`/`wheel`, depending on the distribution);
  otherwise `journalctl` silently shows only your own entries.
- The journal level is INFO (DEBUG with `-v`/`--verbose`). It does not depend
  on `-q`, which only quiets the terminal.
- **User actions.** Every CLI/GUI action that changes something is recorded
  once it has finished, by `journal.audited(action, **details)` (or
  `audit()`). The record holds the outcome (`ok`, `refused`, `incomplete`,
  `failed (…)`) and the acting user, including the `SUDO_USER`/`PKEXEC_UID`
  behind root. The hooks sit at the choke points: the mutating methods of
  `gui/client.py` (backup, cancel, pause, resume, restore, schedule,
  retention), the `auth_helper` client functions (write, chmod, daemon
  restart), `generate_ssh_key`, `run_remote_setup`, config saves in the CLI
  and the wizards, and CLI prune/restore/bootstrap. A new mutating action
  needs an `audited(...)` call and a test. Never put passwords, key material
  or whole config files in the details. Don't audit inside code the daemon
  also runs (e.g. `save_config_toml`), or daemon work is logged as a user
  action.
- The remote receiver logs with `logger` and must keep it off the protocol
  channel (`</dev/null >/dev/null`). Its tests put a fake `logger` first in
  `PATH`.
- Unit tests never write to the real journal: the autouse fixture sets
  `BTRFS_REMOTE_BACKUP_NO_JOURNAL=1`. `test_journal.py` binds a datagram
  socket in `tmp_path` and points `journal.JOURNAL_SOCKET` at it.

## Testing conventions

- Unit tests are hermetic: no root, btrfs, network, D-Bus or display. Every
  subprocess goes through `Runner`; use the `runner` fixture (`FakeRunner` in
  `tests/unit-tests/conftest.py`) with `runner.expect(pattern, stdout=…,
  returncode=…)` and assert with `runner.called_with(fragment)`.
- An autouse fixture points `HOME`/`XDG_CONFIG_HOME` at a temp dir and clears
  `SUDO_*`, so remembered setup values never leak in. Write only under
  `tmp_path`.
- Another autouse fixture, `isolated_systemd`, points the timer drop-in at a
  temp dir, records `systemctl` calls instead of running them, and stubs the
  `nmcli` network checks. Request it by name to assert on
  `.override_file`/`.systemctl`. Anything else that reaches the host
  (`ssh-keyscan`, `/etc`, system services) must be stubbed in the test.
- `pytest-asyncio` runs in `asyncio_mode = "auto"`.
- `test_remote_helper.py` executes the real bash helper (needs `bash`).
- Coverage rules: catch bugs at the cheapest scope; every
  data-transforming function gets unit tests; every destructive operation gets
  a rollback test; every security boundary (remote helper, restore paths,
  remote command construction, D-Bus authorization) gets an attack test.
  Regressions get a test in the same change as the fix.
- System tests live in `tests/systemtests/` (tiers S1–S5), carry
  `@pytest.mark.systemtest` and run as root only inside the disposable VM of
  `tests/systemtests/run-vm.sh`; `conftest.py` refuses to run anywhere else
  (`tests/SYSTEM-TESTS.md` §1). Never add root-requiring tests to
  `tests/unit-tests/`. A bug found by a system test still gets its regression
  test at the cheapest scope (usually a unit test) in the same change.
- In system tests, point the product at fixtures through the configuration,
  never by patching code; mount fixture filesystems below
  `/mnt/brb-systemtest/` (the daemon can write `/mnt`, not pytest's tmp dir);
  restore shared VM state (sshd keys, the receiver, config files) in
  `finally`. Known product gaps are `xfail(strict=True)` with a reason that
  names the defect, never assertions of the broken behavior.

## Style and commits

- Match the surrounding code: `from __future__ import annotations`, type
  hints, dataclasses, module docstrings explaining *why*, `log =
  logging.getLogger(__name__)`. Comments explain intent and security
  reasoning, not mechanics. Follow American spelling.
- User-facing errors should lead with a clear root cause and actionable hints
  (see `ROOT CAUSE:` handling in remote provisioning), consistently in CLI and
  GUI.
- Keep CLI and GUI behavior in sync: features like remote setup, validation
  and defaults are shared through `core/` and exposed by both.
- When behavior changes, update `README.md` in the same commit.
