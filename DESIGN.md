# Design Proposal: `btrfs-remote-backup` — a Time-Machine-like backup tool for KDE Plasma

A Time-Machine-like backup product built on the existing `btrfs-remote-backup.sh`
logic: local read-only Btrfs snapshots, incremental `btrfs send | ssh btrfs receive`
to a remote Btrfs target, and tiered retention/pruning.

The goal is: **install a package, click through a wizard once, then forget about it.**
Status lives in a native KDE system-tray icon; the work is done by a background service.

---

## 1. What exists today (analysis of the shell script)

| Capability | Status in script | Notes for the product |
|---|---|---|
| Read-only local snapshot per subvolume | ✅ | Keep as-is (`btrfs subvolume snapshot -r`) |
| Remote dir prep over SSH | ✅ | Needs to work without interactive `sudo` |
| Tiered pruning (keep-all / daily / weekly) | ✅ | Move to a declarative policy; add monthly/yearly |
| Parent detection for incremental send | ✅ (by name match) | Should match by **UUID**, not by timestamp name |
| Transfer via pipe | ✅ | Needs progress reporting + resumability guard |
| Atomic finalize (snapshot from temp, delete temp) | ✅ | Keep; it is the correct `received_uuid` workaround |
| Local parent cleanup | ✅ | Make policy-driven (keep N local snapshots) |
| Locking | ✅ (PID lockfile) | Replace with systemd service semantics + flock |
| Scheduling | ❌ (cron assumed) | systemd timers + network/AC/idle conditions |
| Restore | ❌ | **Core Time Machine feature** — must be added |
| Config / GUI | ❌ (hardcoded consts) | TOML config + KDE GUI |
| Error surfacing | stdout only | journald + KNotification + tray badge |
| Full send | Blocked by a TODO | Must be a supported first-run path |
| Multiple targets, exclusions, bandwidth limits | ❌ | Add |

Key correctness gaps to fix while porting:
- **Parent selection by name is fragile.** Use `btrfs subvolume show` to compare
  local `UUID` with remote `Received UUID`; that is the only guarantee that
  `btrfs send -p` will succeed.
- `perform_transfer` checks `$?` after a pipeline — with `pipefail` set this is
  fine, but the Python port should read both exit codes explicitly.
- Pruning parses folder names with `sed`/`date`; the port should store metadata
  in a small state DB and treat directory names as opaque labels.
- `finalize_remote` is not guarded against an interrupted rename.

---

## 2. Product concept

**Name (working):** `btrfs-remote-backup` — daemon `btrfs-remote-backup-daemon`, tray app `btrfs-remote-backup-tray`, CLI `btrfs-remote-backup`.

Three user-visible surfaces:

1. **Tray icon (KDE Plasma)** — status at a glance, "Back Up Now", "Restore…", "Settings…".
2. **Restore browser** — a timeline of snapshots; browse files as they were, restore file/folder/whole subvolume.
3. **Setup wizard** — first run: pick subvolumes, pick destination, generate + install SSH key, test, done.

Mental model borrowed from Time Machine:
- One **destination** (remote Btrfs over SSH, or locally attached disk).
- Hourly-ish automatic snapshots, thinned over time.
- A single obvious "restore" affordance.
- Zero required terminal interaction after install.

---

## 3. Technology choice

**Python 3.11+ throughout**, with Qt 6 / KDE Frameworks 6 bindings.

| Component | Tech | Rationale |
|---|---|---|
| Daemon | Python, `asyncio`, systemd system service | Same language as GUI, easy subprocess/pipe handling, distro-packaged |
| IPC | **D-Bus** (`dbus-fast` async, or `QtDBus` on the GUI side) | The native Linux/KDE way; gives free access control via polkit, signals for progress |
| Tray + GUI | **PyQt6** + **PyKDE6 / KDE Frameworks 6** (`KStatusNotifierItem`, `KNotification`, `Kirigami` or `QtWidgets`) | Fully native look & feel, correct tray behaviour in Plasma, theme/icon inheritance |
| Privilege escalation | **polkit** (`org.freedesktop.PolicyKit1`) | Native KDE auth dialog; no `sudo` prompts, no setuid |
| Config | TOML at `/etc/btrfs-remote-backup/config.toml` (system) | Human-readable, editable, GUI writes it via daemon |
| State | SQLite at `/var/lib/btrfs-remote-backup/state.db` | Snapshot inventory, UUIDs, run history, error log |
| Scheduling | systemd timers (`OnCalendar`, `Persistent=true`) | Handles missed runs after suspend/off, standard tooling |
| Packaging | `.deb`, `.rpm`, Arch PKGBUILD, plus a Flatpak-unfriendly note (needs root → distro packages only) | |

Why not Java: JVM startup cost for a tray applet, weaker KDE/Qt integration
(Swing/JavaFX never looks native under Plasma), and no first-class KStatusNotifierItem.
Python + Qt6/KF6 is what Plasma's own tooling ecosystem uses.

Why not C++: the heavy lifting is subprocess orchestration; Python keeps the
project approachable and hackable, matching the origin as a shell script.

---

## 4. Architecture

```
┌──────────────────────────────── user session ─────────────────────────────────┐
│                                                                               │
│   btrfs-remote-backup-tray (PyQt6 + KF6)                                      │
│   ├── KStatusNotifierItem   ── idle / running / error / needs-attention       │
│   ├── Context menu + progress in tooltip                                      │
│   ├── Settings window  (QtWidgets, KDE-styled)                                │
│   └── Restore browser  (timeline + file tree)                                 │
│              │                                                                │
│              │  session→system D-Bus,  org.btrfs.RemoteBackup1                │
└──────────────┼────────────────────────────────────────────────────────────────┘
               │  methods: StartBackup, CancelBackup, GetStatus, ListSnapshots,
               │           MountSnapshot, RestorePaths, GetConfig, SetConfig
               │  signals: StatusChanged, ProgressChanged, BackupFinished, Error
               ▼
┌──────────────────────────────── system scope ─────────────────────────────────┐
│  btrfs-remote-backup-daemon  (systemd system service, root, hardened unit)    │
│  ├── ConfigManager      TOML load/validate/atomic-write                       │
│  ├── Scheduler          drives/observes systemd timer, backoff on failure     │
│  ├── JobRunner          one job at a time, flock, cancellable                 │
│  │    ├── SnapshotStage      btrfs subvolume snapshot -r                      │
│  │    ├── ParentResolver     UUID ↔ received_uuid matching (local + remote)   │
│  │    ├── TransferStage      btrfs send [-p] | pv-style meter | ssh receive   │
│  │    ├── FinalizeStage      remote ro-snapshot + delete temp (atomic-ish)    │
│  │    └── RetentionStage     tiered prune, local + remote                     │
│  ├── RemoteAgent        SSH connection pool (ControlMaster), remote command   │
│  │                      surface restricted to an allow-listed helper script   │
│  ├── StateStore         SQLite inventory + history                            │
│  ├── RestoreService     mount snapshot ro, rsync-out, or full receive-back    │
│  └── DBusService        polkit-checked API                                    │
└───────────────────────────────────────────────────────────────────────────────┘
               │ ssh (key, ControlMaster, compression optional)
               ▼
        remote host: btrfs-remote-backup-helper  (single allow-listed sudo entry)
```

### Why a helper on the remote
The script calls `sudo btrfs …` with interpolated paths over SSH — a command-injection
surface and a `sudo` configuration burden. Replace with one installed script,
`/usr/local/sbin/btrfs-remote-backup-helper`, exposing a fixed verb set
(`prepare`, `list`, `receive`, `finalize`, `delete`, `stat`), validating every path
against the configured destination root, and a single sudoers line:

```
backupuser ALL=(root) NOPASSWD: /usr/local/sbin/btrfs-remote-backup-helper
```

Or, preferred, `command="btrfs-remote-backup-helper"` forced in the target's
`authorized_keys` so the key can do nothing else.

---

## 5. Configuration model

```toml
# /etc/btrfs-remote-backup/config.toml
version = 1

[schedule]
mode         = "hourly"        # hourly | daily | manual | custom
custom       = "*-*-* 02:00:00" # systemd OnCalendar when mode = custom
on_ac_only   = true
require_network = "wifi:home"   # any | ethernet | ssid match
skip_if_metered = true

[[source]]
subvolume = "/"
name      = "root"
enabled   = true

[[source]]
subvolume = "/home"
name      = "home"
enabled   = true
exclude   = ["/home/*/.cache", "/home/*/Downloads"]   # via nested no-cow subvols or send filters

[destination]
type      = "ssh"              # ssh | local
host      = "backup.example.net"
port      = 22022
user      = "backup"
key       = "/var/lib/btrfs-remote-backup/id_ed25519"
path      = "/mnt/backup-disk/btrfs-send-laptop"
bandwidth_limit_kbps = 0        # 0 = unlimited
compression = "auto"            # auto | zstd | none

[retention.remote]
keep_all_hours   = 24
keep_hourly      = 48
keep_daily       = 14
keep_weekly      = 8
keep_monthly     = 12
keep_yearly      = 3

[retention.local]
keep_snapshots   = 2            # parents needed for incrementals

[behaviour]
allow_full_send  = "ask"        # ask | always | never   (fixes the script's TODO)
notify           = "errors"     # all | errors | never
```

The GUI never hand-edits this file; it calls `SetConfig` on the daemon, which
validates, writes atomically, and regenerates the systemd timer drop-in.

---

## 6. Backup job flow (per source, per run)

1. **Preflight** — destination reachable? Btrfs on both ends? Free space
   estimate (`btrfs filesystem usage`)? AC/network conditions met? Lock acquired?
2. **Snapshot** — `btrfs subvolume snapshot -r <src> <SNAPSHOT_BASE>/<name>/<ts>`;
   record local UUID in SQLite.
3. **Resolve parent** — ask remote helper for its snapshot list + `received_uuid`s;
   intersect with local snapshots' UUIDs; pick newest match.
   - No match + `allow_full_send = ask` → daemon emits `Error` with an actionable
     notification ("First backup needs a full transfer of ~180 GB. Start now?").
4. **Transfer** — `btrfs send [-p parent] snap` → optional `zstd` → optional rate
   limit → `ssh … helper receive <temp>`. Progress is derived from
   `btrfs send --no-data` size estimate or from bytes-through-pipe vs. a
   `du`-based estimate, emitted as `ProgressChanged(source, bytes, total, eta)`.
   Cancellable: SIGTERM the pipeline, then clean up.
5. **Finalize** — helper does `snapshot -r temp final && subvolume delete temp`;
   verify via `subvolume show` that `received_uuid` survived; commit to SQLite.
6. **Retention** — apply tiered policy remotely and locally. Policy is computed
   in Python from the SQLite inventory (deterministic, testable), never by
   re-parsing directory names with `date`.
7. **Report** — history row, journald summary, KNotification only per `notify`.

Failure at any stage: roll back the local snapshot and any remote temp subvolume,
mark the run failed, schedule exponential backoff (5 min → 1 h → next timer),
turn the tray icon amber/red.

---

## 7. Restore — the actual "Time Machine" part

Three tiers, all from the same browser window:

1. **Browse & pick files** (most common). Daemon mounts the chosen remote
   snapshot read-only:
   - remote destination → `sshfs`/`rclone mount` of the snapshot dir, or
     `ssh … tar` streaming for selected paths;
   - local destination → direct read-only bind.
   The UI shows a two-pane view: a **timeline slider / snapshot list** on the
   right, a file tree on the left; selecting an older point re-roots the tree.
   "Restore" copies back with permissions/xattrs preserved, into place or into
   `~/Restored <timestamp>/`, with a conflict dialog.
2. **Restore a whole subvolume** — reverse `btrfs send` from remote into a new
   local subvolume `<name>-restored-<ts>`, then offer to swap it in on next boot
   (write the new default subvolume / update fstab, with confirmation).
3. **Bare-metal** — documented CLI path: boot a live ISO, `btrfs-remote-backup restore
   --bootstrap`, which pulls the newest snapshot into a fresh filesystem and
   reinstalls the bootloader. No GUI, but scripted and tested.

Optional nicety, since Btrfs makes it cheap: a **Dolphin service-menu**
("Restore previous versions…") on any file, jumping straight into the browser
filtered to that path.

---

## 8. Tray applet behaviour

`KStatusNotifierItem`, autostarted via `~/.config/autostart` (installed by the package),
category `SystemServices`.

| State | Icon | Tooltip |
|---|---|---|
| Idle, recent backup OK | `document-save-symbolic` (normal) | "Last backup: 42 minutes ago" |
| Running | animated / `view-refresh` overlay, `Status = Active` | "Backing up /home — 3.2 GB of 8.1 GB, ~4 min left" |
| Warning (stale > 2× interval, low space) | `Status = NeedsAttention`, amber overlay | "No backup for 3 days — destination unreachable" |
| Error | red overlay + `KNotification` | "Backup failed: transfer aborted (see details)" |

Context menu:
```
btrfs-remote-backup
───────────────────
Last backup: Today, 14:05  ✓
Back Up Now
Cancel Backup            (only while running)
──────────────────
Restore Files…
Snapshot History…
──────────────────
Settings…
Pause Automatic Backups  ▸  1 hour / Until tomorrow / Until re-enabled
Quit
```

Native-look requirements, non-negotiable:
- Qt6 with the Breeze style, **no custom stylesheets**, no hardcoded colours.
- All icons from the icon theme via `QIcon::fromTheme` (symbolic where the tray expects it).
- `KAboutData` + standard KDE About dialog; `KConfigDialog`-style settings layout.
- Notifications via `KNotification` with a `.notifyrc` so users can configure them in
  System Settings → Notifications.
- Full i18n through `KLocalizedString` (`ki18n`), RTL-safe layouts.
- A **Plasma applet** variant (QML/Kirigami) can be added later for users who prefer
  a widget over an SNI; the D-Bus API makes this a thin extra front-end.

---

## 9. Security model

- Daemon runs as root but with a hardened unit: `ProtectSystem=strict`,
  `ProtectHome=read-only` (needs read of `/home` subvol only via snapshots),
  `PrivateTmp`, `NoNewPrivileges`, `RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6`,
  `SystemCallFilter=@system-service`, `CapabilityBoundingSet=CAP_SYS_ADMIN CAP_DAC_READ_SEARCH`.
- polkit actions, so a non-admin user can trigger a backup but not reconfigure:
  | Action | Default |
  |---|---|
  | `org.btrfs.remotebackup.backup-now` | `yes` (active session) |
  | `org.btrfs.remotebackup.restore` | `auth_admin_keep` |
  | `org.btrfs.remotebackup.configure` | `auth_admin` |
- GUI privileged writes (`gui/auth_helper.py`) prompt once via `pkexec` and
  then reuse a narrowly-scoped root helper for 5 minutes: the helper only
  performs atomic file writes over a length-limited pipe protocol (no
  shell), enforces the deadline itself, and exits when it expires or the
  GUI disappears.
- SSH key generated by the wizard, `0600`, owned by root, stored in
  `/var/lib/btrfs-remote-backup/`; never in a user's `~/.ssh`.
- Remote key restricted with `command=`, `no-port-forwarding`, `no-pty`.
- No shell interpolation of user-controlled paths: all subprocesses via
  `subprocess` argument lists; remote calls go through the verb-based helper.
- Optional at-rest encryption of the destination is **out of scope** (`btrfs send`
  is plaintext-structured); document LUKS-on-the-target as the answer.

---

## 10. First-run wizard (installation UX)

```
1. Welcome            → explains snapshots vs. backups, Btrfs requirement
2. Choose what        → auto-detects Btrfs subvolumes, pre-ticks / and /home,
                        warns about /var/lib/{docker,libvirt} and swapfiles
3. Choose where       → [Remote over SSH] or [Attached disk]
                        remote: host / port / user / path; "Test connection"
4. Set up access      → generates key, shows the exact one-liner to run on the
                        remote (or offers password-based auto-install à la ssh-copy-id),
                        installs the remote helper, verifies Btrfs + sudo rule
5. Schedule & retention → three presets (Conservative / Balanced / Space-saving)
                        + "Customise…" expander
6. First backup        → explicit consent for the full send, with size estimate
                        and time estimate; live progress
```

Package post-install enables `btrfs-remote-backup-daemon.service` but the timer stays inactive
until the wizard completes.

---

## 11. Repository layout

```
btrfs-remote-backup/
├── src/btrfs_remote_backup/
│   ├── core/        btrfs.py  remote.py  snapshots.py  retention.py
│   │                parents.py  transfer.py  runner.py  lock.py  setup.py
│   ├── daemon/      main.py  api.py  dbus_service.py  authz.py
│   │                manager.py  scheduler.py  notify.py
│   ├── restore/     service.py  bootstrap.py
│   ├── gui/         tray.py  presenter.py  client.py  wizard.py
│   │                restore_browser.py  settings.py  history.py  wizard_presenter.py
│   ├── cli/         main.py            # btrfs-remote-backup: parity with the GUI
│   ├── config.py    state.py  job.py  errors.py  i18n.py
├── remote/          btrfs-remote-backup-helper
├── po/              btrfs-remote-backup.pot  de.po  compile_mo.py
├── data/
│   ├── systemd/     daemon service + oneshot service + timer
│   ├── dbus/        org.btrfs.RemoteBackup1.conf
│   ├── polkit/      org.btrfs.remotebackup.policy
│   ├── applications/ notifyrc/ config/ servicemenus/ plasma/
├── docs/            bare-metal-restore.md
├── tests/           unit (retention, parents, config, presenter, api, helper, setup, wizard)
│                    plus flow tests with faked subprocesses
├── install.sh
└── DESIGN.md  README.md
```

Testing note: retention and parent-resolution logic must be pure functions over
the SQLite inventory so they are unit-testable without root. Integration tests
create two loopback Btrfs images and run a real send/receive over `ssh localhost`.

---

## 12. Roadmap

| Milestone | Content | Status |
|---|---|---|
| **M0 — Port** | Script logic → `core/` Python modules, UUID-based parents, SQLite inventory, `btrfs-remote-backup` CLI with the same behaviour as today. No GUI. | ✅ done |
| **M1 — Service** | Daemon, D-Bus API, systemd units + timer, polkit, remote helper, hardened unit, notifications. | ✅ done |
| **M2 — Tray** | KStatusNotifierItem, status/progress, Back Up Now / Cancel, Settings window. | ✅ done |
| **M3 — Restore** | Snapshot browser, file-level restore, whole-subvolume restore. | ✅ done |
| **M4 — Onboarding** | Wizard, SSH key provisioning, remote helper auto-install, presets. | ✅ done |
| **M5 — Polish** | i18n, Dolphin service menu, distro packages, bare-metal docs, Plasma applet variant. | ✅ done |

### Deviations from this design, as built

A few things turned out differently once implemented; the design above is kept
as written, and this section records where the code diverges and why.

* **`daemon/api.py` sits between D-Bus and the manager.** dbus-fast's `@method`
  decorator replaces the function body at class-creation time, so decorated
  methods cannot be called in-process and would have been untestable. All logic
  and authorisation live in `BackupApi`; `dbus_service.py` is pure marshalling.
* **GUI logic is split from the Qt views.** `gui/presenter.py` and the
  `format_*`/`sort_*` helpers are Qt-free and unit-tested; `tray.py`,
  `restore_browser.py`, `settings.py` and `history.py` only render them. This
  keeps the test suite runnable headless.
* **`QSystemTrayIcon` rather than a direct KStatusNotifierItem binding.** Qt maps
  it onto the StatusNotifierItem protocol that Plasma consumes, which avoids a
  hard PyKDE6 dependency while producing the same native result. A Kirigami
  Plasma applet remains possible in M5 via the same D-Bus API.
* **The remote helper parses `SSH_ORIGINAL_COMMAND` manually.** The obvious
  `eval "set -- $SSH_ORIGINAL_COMMAND"` is a root-shell hole on the backup host;
  the helper does its own quote-aware splitting and rejects shell
  metacharacters instead.
* **Two systemd units, not one.** `btrfs-remote-backup-daemon.service` is the
  long-lived service for the tray, while the timer triggers a separate oneshot
  `btrfs-remote-backup.service`. That way a scheduled backup does not depend on
  a logged-in session, and the timer's `Persistent=true` catch-up works normally.

**Definition of "easy to use"** for acceptance: a user installs the package,
runs the wizard, and never opens a terminal again — including for restore.
