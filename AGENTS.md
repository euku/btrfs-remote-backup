# AGENTS.md

Guidance for coding agents working in this repository. Read this first, then
`README.md` (user-facing behaviour) and `DESIGN.md` (architecture and intent).
`tests/TEST-SCOPES.md` says what belongs in which test suite.

## What this project is

`btrfs-remote-backup` is a Time-Machine-style backup tool for Linux/KDE Plasma.
It takes read-only Btrfs snapshots and ships them with `btrfs send | btrfs
receive` to a remote host over SSH or to a locally attached Btrfs disk, then
thins old snapshots with tiered retention.

Parts:

- **Root daemon** (`btrfs-remote-backup-daemon`) — the only owner of backup
  jobs. Owns `org.btrfs.RemoteBackup1` on the **system** D-Bus, authorizes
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
```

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
packaging/build-package.sh  .deb/.rpm via fpm
install.sh                source install / --uninstall (root)
tests/unit-tests/         hermetic unit tests (the only implemented suite)
tests/systemtests/        designed only (see tests/SYSTEM-TESTS.md), not implemented
docs/bare-metal-restore.md
```

`DESIGN.md` §12 shows a slightly idealized layout (e.g. it names the remote
script `btrfs-remote-backup-receiver` and lists `prune-remote.sh` and a prune
timer unit in `data/systemd/`). The tree above is what actually exists: the
repo file is `remote/btrfs-remote-backup-helper`, installed under the
`…-receiver` name, and the remote prune timer is created by `setup-remote.sh`.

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
   root-owned or are group/other-writable. Never let the client choose a path,
   a root, a btrfs verb, or a deletion target.
4. **Protocol lockstep.** The wire format in `core/protocol.py`/`core/remote.py`
   and `remote/btrfs-remote-backup-helper` must change together. On any
   significant helper change bump `HELPER_VERSION` in the helper (semver:
   PATCH fix, MINOR compatible addition, MAJOR breaking) **and**
   `EXPECTED_HELPER_VERSION` in `core/remote.py`; raise
   `MINIMUM_HELPER_VERSION` only for critical/breaking changes (below it the
   client refuses to back up).
5. **Parents are matched by UUID**, local `UUID` ↔ remote `received_uuid`.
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
10. **No migration code.** Config v2 and the `BRB/1` deployment are a
    deliberate clean break (`DESIGN.md` §13). Do not add compatibility layers,
    legacy helper modes (`bare-helper`/`sudo-helper`), or `migrate`/`adopt`
    commands.
11. **Polkit is the local authorization boundary**: backup for active
    sessions; restore and configuration changes need admin. New D-Bus methods
    must go through `daemon/authz.py`.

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
  **all** of `install.sh`, `packaging/build-package.sh` and
  `[tool.setuptools.data-files]` in `pyproject.toml`.
- New systemd/D-Bus/polkit/desktop files must be added to `install.sh`
  (install **and** `--uninstall`) and `packaging/build-package.sh`.
- The daemon unit is hardened (`ProtectSystem=strict`, `ProtectHome=read-only`,
  limited `ReadWritePaths` and capabilities). New write locations need a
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
- Rules from `tests/TEST-SCOPES.md`: catch bugs at the cheapest scope; every
  data-transforming function gets unit tests; every destructive operation gets
  a rollback test; every security boundary (remote helper, restore paths,
  remote command construction, D-Bus authorization) gets an attack test.
  Regressions get a test in the same change as the fix.
- System tests requiring real Btrfs/SSH are marked `@pytest.mark.systemtest`
  and are not implemented yet; do not add root-requiring tests to
  `tests/unit-tests/`.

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
