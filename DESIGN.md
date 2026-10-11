# `btrfs-remote-backup` — architecture and setup redesign

**Status: proposed replacement for the current deployment contract**

This design keeps the product that already exists: the CLI, the root daemon,
the systemd scheduler, the D-Bus API, the tray applet, the setup wizard, the
restore browser, Dolphin integration, notifications, i18n, local destinations,
SSH destinations, compression, bandwidth limits, network/power filters, and
tiered retention. The redesign changes the unreliable remote setup and the
boundary between those existing interfaces and the backup engine; it does not
turn the project into a CLI-only tool.

The primary user experience remains:

> Install once, complete setup once, choose the initial retention policy, and
> then let the system service run backups whether or not a user is logged in.

## 1. Goals and decisions

### Goals

* One canonical, automated remote deployment. There are no
  `bare-helper`/`sudo-helper` modes and no runtime guessing about how a key was
  installed.
* The local daemon remains the single owner of backup jobs. The GUI, tray, CLI,
  systemd timer, and D-Bus clients all use the same manager and state.
* A backup works without a logged-in session. The daemon is a system service;
  the user session is only a client.
* Existing user-visible features and configuration controls remain available.
  Setup presents them in a sensible order instead of requiring manual TOML,
  SSH, sudoers, and key setup.
* The first backup's retention policy is selected and persisted **before** the
  first full send. The user can choose a preset or set every retention tier.
* Full sends are explicit and incremental parents are selected using Btrfs UUID
  relationships, never by timestamp names alone.
* A failed or interrupted transfer is recoverable and cannot be mistaken for a
  completed snapshot.
* The remote privilege boundary is small, fixed, and auditable.

### Explicit architectural changes

These are intentional changes, not accidental feature removals:

* The old remote deployment variants and raw remote command surface are
  replaced by one versioned receiver protocol.
* Existing installations are not migrated. This is a breaking deployment and
  configuration change; users run the new setup again. See section 13.
* The legacy hard-coded shell script is no longer a second backup engine. The
  CLI/daemon implementation is authoritative.

Nothing else is removed by this design. In particular, the daemon, D-Bus,
polkit, tray, GUI, scheduler filters, restore functions, local destinations,
notifications, and retention controls remain part of the product.

## 2. What caused the reported failure

The reported run ends with:

```text
 destination helper mode: bare-helper
 btrfs receive exited 1: ERROR: cannot open /mnt/1tb_ssd: Operation not permitted
```

This is not fixed reliably by changing the mode probe or recursively changing
permissions. `btrfs receive` needs the Btrfs privilege/capability and access
through the mount's parent directories. Owning the leaf backup directory does
not make an ordinary SSH account able to perform a receive.

The current deployment contract permits the client and destination to disagree
in several independent ways:

* a forced key may invoke the helper directly as the unprivileged account or
  through `sudo`;
* the client guesses the mode from a successful `true` command, which proves
  command dispatch but not root privilege;
* the helper root is rewritten into a script or supplied by an environment
  assignment;
* `SSH_ORIGINAL_COMMAND` contains a shell-like string that must be parsed;
* the client sends paths and raw Btrfs verbs that the destination must interpret.

The replacement makes the privilege path deterministic:

```text
SSH key
  -> forced command
  -> sudo -n /usr/local/libexec/btrfs-remote-backup-receiver --stdio
  -> root receiver
  -> fixed destination root from root-owned receiver.conf
  -> btrfs receive
```

The backup account itself does not own or traverse the destination data. The
receiver runs as root and proves that fact during preflight by performing a
real, non-destructive capability and destination check. There is no `true`
probe that can be mistaken for a receive test.

## 3. Product architecture

```text
 ┌──────────────────────────── logged-in user session ────────────────────────┐
 │  tray applet / setup wizard / restore browser / Dolphin / CLI client        │
 │                 │                                                           │
 │                 │ session -> system D-Bus, polkit-authorised               │
 └─────────────────┼───────────────────────────────────────────────────────────┘
                   ▼
 ┌──────────────────────────── system scope, root ────────────────────────────┐
 │ btrfs-remote-backup-daemon.service                                          │
 │  ├─ D-Bus API and polkit authorisation                                      │
 │  ├─ scheduler/condition evaluator                                           │
 │  ├─ one-job manager + flock                                                 │
 │  ├─ configuration and SQLite state/history                                  │
 │  ├─ local/SSH destination backends                                         │
 │  ├─ snapshot, UUID parent, transfer, finalize, retention                   │
 │  └─ restore/bootstrap service                                               │
 │                                                                            │
 │ btrfs-remote-backup.timer                                                   │
 │  └─ wakes/requests the daemon, including Persistent=true catch-up          │
 └───────────────────────────────┬─────────────────────────────────────────────┘
                                 │ SSH protocol or local Btrfs operations
                                 ▼
 ┌──────────────────────────── backup host ────────────────────────────────────┐
 │ dedicated btrfs-backup account                                              │
 │   forced SSH key -> fixed root receiver -> Btrfs destination                │
 │   remote retention policy/timer                                            │
 └─────────────────────────────────────────────────────────────────────────────┘
```

### 3.1 The daemon is the job owner

`btrfs-remote-backup-daemon.service` is a long-running system service. It is
started at boot and does not depend on a desktop session. It owns:

* the backup queue and one-job-at-a-time lock;
* scheduled and manually requested runs;
* preflight, snapshot, send/receive, finalization, rollback, and pruning;
* the SQLite run history and snapshot inventory cache;
* status/progress/error signals;
* restore and bare-metal operations;
* configuration validation and atomic configuration updates.

The daemon is not replaced by a per-user process. If no user is logged in, the
systemd timer still requests a scheduled run and the daemon performs it. If a
user is logged in, the tray and GUI observe the same run rather than starting a
second one.

### 3.2 Systemd timer and daemon coordination

The timer remains because it gives correct boot/suspend semantics and standard
administration:

* `Persistent=true` catches up a missed schedule;
* `OnCalendar` is generated from the configured hourly/daily/custom schedule;
* the timer can wake the daemon without a user session;
* the daemon remains the authority for conditions, locking, queueing, and
  status.

The timer starts a small oneshot trigger that asks the daemon to run its
scheduled job over the system D-Bus. It does not implement a second backup
engine. If the daemon is not running, systemd starts it first. A D-Bus-triggered
manual run and a timer-triggered run therefore share the same lock and state.

The scheduler retains all existing conditions:

* hourly, daily, manual, and custom calendar modes;
* `Persistent=true` missed-run behavior;
* AC-only operation;
* required network mode or SSID/network filter;
* skip on a metered connection;
* pause for a period or until re-enabled;
* explicit manual override where the existing CLI/GUI offers it.

The condition result is visible in the tray, CLI status, history, and journal.
A skipped scheduled run is not reported as an unexplained transfer failure.

### 3.3 Interface rule: GUI, tray, and CLI are D-Bus clients

The daemon API is the single local interface for operations. The CLI and GUI
must not each contain their own SSH setup, snapshot, transfer, or retention
logic.

The existing surfaces remain:

* **CLI** — scripting, servers, setup without a display, status, backup,
  snapshots, browse, restore, prune, and bootstrap.
* **Tray applet** — idle/running/warning/error state, progress, Back Up Now,
  Cancel, Restore, History, Setup, Settings, pause, and notifications.
* **Setup wizard** — source discovery, destination provisioning, access test,
  schedule, network/power conditions, initial retention, and first-backup
  consent.
* **Restore browser** — snapshot timeline, file tree, file/folder restore,
  whole-subvolume restore, and Dolphin context-menu entry.

The daemon exposes the existing API concepts (`StartBackup`, `CancelBackup`,
`GetStatus`, `ListSnapshots`, `Browse`, `RestorePaths`, `GetConfig`,
`SetConfig`) plus explicit setup/check/retention operations where needed.
`StatusChanged`, `ProgressChanged`, `BackupFinished`, `Error`, and configuration
signals keep the tray and GUI live. Polkit remains the authorization boundary:
starting a backup may be allowed for an active session, while changing system
configuration, provisioning SSH, and restoring in place require the existing
administrative authorization.

## 4. Installation and setup: minimum user work

### 4.1 Local installation

The package or source installer installs the complete product in one step:

```console
sudo apt install btrfs-remote-backup
```

or, from this checkout:

```console
sudo ./install.sh
```

The installation includes the CLI, daemon, GUI/tray entry point, systemd
units, D-Bus policy, polkit actions, notifications, desktop/service-menu
files, translations, and the remote setup assets. There is no second
`pip install '.[gui]'` step for a normal installation.

Installation does not enable the timer before configuration exists. It may
start the daemon so the tray can connect, but an unconfigured daemon must remain
idle and must report `Setup required` rather than attempting a backup.

The installer creates root-owned state/config directories and an example only
where the package convention requires one. The setup wizard is the supported
way to create a working configuration; an example file must never be mistaken
for a usable destination.

### 4.2 One setup flow

The supported first-run command is:

```console
sudo btrfs-remote-backup setup
```

or:

```console
btrfs-remote-backup setup --gui
```

If the configuration file is absent, this command first installs the packaged
`config.example.toml` as a root-owned initial file. An existing file, including
the unmodified example, is the starting point: its destination, retention,
schedule, and paths are kept unless a flag overrides them. Setup therefore
does not require `--host` when the example already names one. An interactive
run prompts only for values that are still missing. Non-interactive runs must
supply those missing values with flags.

The wizard asks only for information that cannot be safely inferred:

1. **What to protect** — detect mounted Btrfs subvolumes and propose `/` and
   `/home`; allow source selection, stable names, enabled state, and existing
   exclusion controls.
2. **Where to store it** — choose a locally attached Btrfs destination or
   remote SSH destination. For SSH, enter the administrator host and target
   path. The runtime backup account, key location, and helper path are generated
   rather than invented by the user.
3. **Access setup** — generate the root-owned Ed25519 key, verify the host key,
   install the canonical remote receiver, validate Btrfs and privilege, and
   run a real end-to-end preflight. No hand-edited `authorized_keys`, sudoers,
   or `curl | sudo bash` is part of the normal flow.
4. **Schedule and conditions** — retain hourly/daily/manual/custom schedule,
   AC-only, network filter, metered-network behavior, and pause settings.
5. **Initial retention policy** — choose a preset or edit the complete policy
   before the first backup. The policy is shown in a review screen and written
   atomically before the destination is enabled.
6. **First backup** — show the full-send warning and estimated transfer. The
   user explicitly starts it or leaves the timer waiting for
   `backup --full`/Back Up Now with full-send confirmation.

The CLI wizard presents the same steps as text prompts. `setup` accepts
non-interactive flags for automation, including repeated `--source`, destination
parameters, schedule settings, and retention values.

### 4.3 First backup retention is user-controlled

Retention is not silently selected after the first transfer. The initial setup
must collect and persist:

```toml
[retention.remote]
keep_all_hours = 24
keep_hourly    = 48
keep_daily     = 14
keep_weekly    = 8
keep_monthly   = 12
keep_yearly    = 3

[retention.local]
keep_snapshots = 2
```

The wizard offers the existing presets (Conservative, Balanced, and
Space-saving) and a Custom option. Custom mode exposes every remote tier and
local parent count. The CLI supports the same operation, for example:

```console
sudo btrfs-remote-backup setup \
  --retention-preset conservative
```

or explicit `--keep-all-hours`, `--keep-daily`, and corresponding options.

Before the first full send, the daemon:

1. validates the policy and displays it in the confirmation summary;
2. stores it in the local config/state atomically;
3. configures the remote retention policy through the canonical receiver (or
   the local backend directly);
4. reports any existing snapshots that the policy would remove;
5. requires confirmation if applying the policy would delete anything;
6. starts the full transfer only after the policy is accepted.

The just-created snapshot is never a retention candidate in the same run. A
policy change later follows the same review/confirmation path and is applied by
the daemon's normal prune stage and the remote retention service.

## 5. Configuration model

The existing configuration capabilities remain; the setup wizard writes them
instead of requiring the user to assemble them. A representative generated
file is:

```toml
version = 2
language = "auto"   # auto | en | de -- interface language; logs stay English

[paths]
snapshot_base = "/mnt/btrfs-remote-backup-snapshots"
state         = "/var/lib/btrfs-remote-backup/state.db"
lock          = "/run/btrfs-remote-backup.lock"

[schedule]
mode            = "hourly"        # hourly | daily | manual | custom
custom          = "*-*-* 02:00:00" # used for custom
on_ac_only      = true
require_network = "any"           # any | ethernet | Wi-Fi/SSID filter
skip_if_metered = true

[[source]]
subvolume = "/"
name      = "root"
enabled   = true
# exclude = [...]                 # retained when configured

[[source]]
subvolume = "/home"
name      = "home"
enabled   = true

[destination]
type = "ssh"                      # ssh | local
host = "backup.example"
port = 22
user = "btrfs-backup"             # generated; not manually required
key  = "/var/lib/btrfs-remote-backup/id_ed25519"
remote_path = "/mnt/backup-disk/btrfs-remote-backup"   # path for type = "ssh"
# local_path = "/mnt/usb-backup/btrfs-remote-backup"   # path for type = "local"

bandwidth_limit_kbps = 0
compression = "auto"              # auto | zstd | none

[retention.remote]
keep_all_hours = 24
keep_hourly    = 48
keep_daily     = 14
keep_weekly    = 8
keep_monthly   = 12
keep_yearly    = 3

[retention.local]
keep_snapshots = 2

[behaviour]
allow_full_send = "ask"           # ask | always | never
notify          = "errors"         # all | errors | never
```

The exact existing schema remains accepted where practical; version 2 is a
clean break rather than a compatibility promise. The important point is that
fields are not removed merely to make the implementation shorter. In
particular, the following remain first-class configuration:

* local and SSH destinations;
* sources, names, enabled state, and configured exclusions;
* compression and bandwidth limiting;
* all remote and local retention tiers;
* full-send policy and notification policy;
* schedule mode, custom calendar, AC condition, network filter, and metered
  network behavior;
* state, lock, and local snapshot paths.

The key and helper values are generated and validated by setup. They may remain
visible in `config` output for diagnostics, but users do not need to invent
those values.

## 6. Canonical remote deployment

The remote setup replaces only the fragile deployment variants, not SSH
backups themselves. It requires a Linux host with Btrfs, OpenSSH server, sudo,
and the tools needed for the selected compression/retention features.

The installer creates a dedicated `btrfs-backup` account, a root-owned
receiver, a root-owned destination configuration, and a restricted key. The
backup account does not own the destination directory. The receiver's fixed
root is stored in `/etc/btrfs-remote-backup/receiver.conf`; it is never supplied
through `BTRFS_REMOTE_BACKUP_ROOT`, rewritten into a script with `sed`, or
accepted from a client request.

The one privilege path is:

```text
forced authorized_keys command
  -> sudo -n /usr/local/libexec/btrfs-remote-backup-receiver --stdio
  -> root receiver
```

The key includes no TTY, port forwarding, agent forwarding, X11 forwarding, or
user startup file. The sudoers rule permits exactly the absolute receiver and
its fixed `--stdio` mode. The receiver rejects a non-empty
`SSH_ORIGINAL_COMMAND`; the client opens the SSH session without a remote shell
command and speaks the protocol on standard input/output.

A local destination uses the same daemon/job/retention interfaces but skips
SSH and invokes the local Btrfs backend. Local attached-disk support is not
removed.

## 7. Remote protocol

The receiver is a versioned protocol endpoint, not a general-purpose command
helper. It supports structured operations such as:

* `HELLO` — receiver/protocol version, filesystem identity, capabilities, and
  free-space information;
* `INVENTORY` — verified final snapshots and their UUID/`received_uuid` pairs;
* `RECEIVE` — one full or incremental stream into an isolated transaction;
* `SET_RETENTION` — validate and persist a retention policy within configured
  bounds;
* `PRUNE` — apply that policy without accepting arbitrary paths;
* `EXPORT` — read-only restore data in a later protocol extension;
* `RECOVER` — remove only validated stale incoming transactions.

The request header is length-limited and uses validated fields. A receive frame
contains source ID, snapshot ID, source UUID, parent metadata, and compression
mode, followed by the raw Btrfs stream. It does not contain a remote filesystem
path or a shell command.

The client never sends `mkdir`, `ls`, `rm`, `sudo`, `btrfs`, an environment
assignment, or a shell pipeline over SSH. All paths are constructed by the
receiver below its configured root. This removes the current helper-mode
ambiguity and makes the actual root privilege testable.

`none` and `zstd` remain supported. `auto` keeps the existing behavior: the
client and receiver negotiate zstd during `HELLO`, and the daemon falls back to
plain transfer with a visible warning if it is unavailable. The remote side
never receives a client-generated `zstd | btrfs receive` shell pipeline.

Retention configuration is sent before the first transfer and whenever the
user changes it. `PRUNE` accepts only the validated policy and source namespace;
it does not accept arbitrary deletion paths. The receiver still performs all
Btrfs deletion operations as root.

## 8. Backup transaction and correctness

The daemon processes each enabled source independently while holding the
existing `flock` so two daemon jobs cannot overlap. It records run state in
SQLite and journald; the database is an index/history, not the sole source of
truth.

### Preflight

Before creating a local snapshot, the daemon checks:

* source existence, Btrfs filesystem/subvolume identity, free local space, and
  valid staging location;
* configured AC/network/metered conditions for scheduled runs;
* SSH host key, authentication, receiver protocol, destination Btrfs identity,
  remote permissions, and free space;
* selected compression and bandwidth tools;
* retention policy validity and remote policy version;
* a valid lock and no conflicting source transaction.

A failed preflight does not create a local snapshot or start a stream.

### Parent selection

1. Create a read-only local snapshot and read its UUID.
2. Request the remote inventory, including `received_uuid`.
3. Match remote `received_uuid` to the UUID of a local snapshot that is still
   available.
4. Select the newest valid match and send with `btrfs send -p`.
5. If no match exists, use a full send only when explicitly forced/allowed by
   the configured `allow_full_send` policy and the user confirmation rules.
   Otherwise report `NEEDS_FULL`.

Directory names are labels only. Renaming, recreating, or restoring a snapshot
cannot manufacture a valid incremental parent.

### Receive and finalize

The receiver:

1. validates source ID, snapshot ID, UUID, and compression;
2. receives into `<root>/<source>/incoming/<snapshot-id>`;
3. checks receive status independently from the sender status;
4. verifies the received UUID;
5. creates the final read-only snapshot using the Btrfs-preserving
   finalization operation;
6. deletes only the matching incoming subvolume;
7. verifies the final `received_uuid` and returns structured success.

The final snapshot is not included in inventory until all postconditions pass.
If a final snapshot with the expected UUID already exists, the request returns
`ALREADY_COMPLETE`, making a lost SSH response safe to retry. A collision with
a different UUID is a hard error.

The local snapshot is deleted only after remote finalization succeeds and local
retention confirms that it is no longer needed as a parent. A sender failure,
receiver failure, finalization failure, or retention failure has a distinct
stage in the error and history record.

### Interrupted runs

* Interrupted receives leave only a validated incoming transaction, never a
  completed inventory item.
* The next preflight can recover stale incoming transactions by ID and age.
* A connection loss after successful receive is resolved through UUID inventory,
  not by blindly retransmitting.
* Unknown or malformed remote entries are reported and quarantined, not
  recursively deleted.

## 9. Retention policy and restore

### 9.1 Retention

Retention remains a pure, testable policy over snapshot metadata. It retains
all snapshots in the recent window, then the newest eligible snapshots in
hourly/daily/weekly/monthly/yearly buckets according to the configured values.
The current snapshot is protected from the current prune operation.

The daemon applies the policy to both local staging snapshots and the remote
backend. For SSH, the receiver performs the remote operation as root after
validating the policy and the selected namespace. A destination-local timer
may also run the same policy as a safety net; it does not replace the daemon's
state/reporting path.

The initial policy is selected before the first full backup as described in
section 4.3. Changing it from Settings or the CLI shows the planned deletions,
requires the existing authorization/confirmation, persists it atomically, and
reports the result in history and notifications.

### 9.2 Restore and browse

Restore remains a first-class feature:

* snapshot listing and timeline browsing;
* read-only browsing of a remote or local snapshot;
* file/folder restore into `~/Restored <snapshot>/` by default;
* explicit target and overwrite modes;
* whole-subvolume restore into a new subvolume;
* bare-metal bootstrap from a live ISO;
* Dolphin “Restore previous versions…” integration.

The daemon owns mounts, SSHFS/streaming, permission/xattr-preserving copies,
rsync integration where configured, and whole-subvolume receive. The GUI and
CLI call the same restore methods. No restore action overwrites the live
subvolume without explicit confirmation.

## 10. Daemon, scheduling, GUI, and tray behavior

### Daemon service

The daemon remains a hardened root system service with restart-on-failure. It
loads config, owns the D-Bus name `org.btrfs.RemoteBackup1`, manages the job
queue, and writes journald/SQLite history. It must be usable with no graphical
session and no user home directory mounted.

### Tray

The tray remains an unprivileged per-user client, normally autostarted at
login. It shows idle/running/warning/error and stale-backup state, progress,
network/power skips, and the last retention result. Its menu continues to offer:

```text
Back Up Now
Cancel Backup
Restore Files…
Snapshot History…
Setup Wizard
Settings…
Pause Automatic Backups
Quit
```

It never invokes `ssh`, `btrfs`, or `sudo` itself. It calls D-Bus and listens
to daemon signals. This prevents the tray from creating a second, less secure
execution path.

### GUI and setup wizard

The PyQt6/KDE-facing components remain installed and retain native icons,
notifications, translations, RTL-safe layouts, settings, history, restore
browser, and Dolphin integration. GUI logic remains separated into Qt-free
presenters where useful, but all actions are submitted to the daemon API.

The wizard's final page shows the exact initial retention policy, full-send
size/consent, schedule conditions, and the result of the destination preflight.
It must not report setup complete until the same path used by the daemon has
successfully performed a receiver privilege check.

## 11. Security model

### Local

* The daemon runs as root because it snapshots and reads all selected sources.
  Its systemd unit keeps `NoNewPrivileges`, private temporary storage,
  restricted address families, an appropriate capability bounding set, and
  explicit writable paths, but sandbox settings are tested against separate
  filesystems and nested subvolumes before release.
* CLI and GUI users never get a setuid helper. D-Bus calls are authorized with
  polkit according to operation: backup/status for active sessions, restore and
  configuration changes requiring administrator authorization.
* Private SSH keys and known-hosts are root-owned. Changed host keys stop a
  backup rather than being silently accepted.
* Local subprocesses use argument arrays; no user-controlled path reaches
  `eval` or an interpolated shell pipeline.

### Remote

* The dedicated account cannot obtain a shell or forwarding channel.
* The account cannot access the destination directory directly; only the
  fixed receiver can reach it as root.
* The root receiver accepts a finite protocol, validates all IDs and policies,
  uses a root-owned destination configuration, and has no arbitrary command or
  path operation.
* Retention requests accept a policy/namespace, not a deletion path. Completed
  snapshots cannot be deleted by arbitrary SSH commands.
* Parent directories, receiver, config, sudoers, and authorized keys are
  checked for unexpected writability during setup and `check`.

SSH protects data in transit. LUKS remains the recommended protection for a
destination disk at rest; Btrfs send is not an encryption format.

## 12. Installation files and implementation shape

The existing product structure remains, with the remote boundary simplified:

```text
src/btrfs_remote_backup/
  cli/main.py                 # thin CLI/D-Bus client
  config.py                   # full schema and atomic writer
  state.py                    # SQLite history/inventory
  core/
    btrfs.py remote.py        # local and canonical SSH backends
    protocol.py               # framed receiver protocol
    parents.py transfer.py    # UUID matching and checked pipeline
    retention.py runner.py    # pure policy and subprocess execution
    setup.py                   # wizard/provisioning orchestration
  daemon/
    main.py manager.py        # long-running root job owner
    api.py dbus_service.py    # D-Bus API/signals
    scheduler.py authz.py     # timer/condition/polkit behavior
  gui/
    tray.py wizard.py settings.py restore_browser.py
    client.py presenter.py history.py
  restore/
    service.py bootstrap.py
remote/
  btrfs-remote-backup-receiver
  setup-remote.sh
  prune-remote.sh
data/systemd/
  btrfs-remote-backup-daemon.service
  btrfs-remote-backup.service
  btrfs-remote-backup.timer
  btrfs-remote-backup-prune.timer
```

The package continues to ship D-Bus policy, polkit actions, notifications,
desktop/autostart files, service menus, Plasma assets, and translations. The
GUI is not an optional afterthought in the architecture; it is a client of the
same daemon API.

## 13. Breaking deployment policy — no migration

There is deliberately **no migration implementation or compatibility layer**.
The new remote protocol, configuration version, service layout, and key setup
may break existing installations.

The supported upgrade procedure is simply:

1. install the new package;
2. stop/replace the old services as part of installation;
3. run the new setup wizard/CLI again;
4. perform a new preflight and an explicit first full backup.

The project does not promise to import old TOML, SQLite state, keys, helper
modes, or remote inventories. Existing remote data is not automatically
adopted as an incremental parent. It may remain on disk for the operator to
inspect or remove manually, but it is outside the new installation contract.
There is no `migrate`, `adopt`, compatibility probe, or old-helper fallback.

This is intentionally a clean break. It keeps the new code free from the
ambiguous combinations that caused the original failure.

## 14. Acceptance tests

The implementation is complete only when the following pass with real Btrfs
loopback filesystems and a real restricted SSH account:

1. Fresh local setup installs daemon, timer, D-Bus, polkit, tray, GUI assets,
   and translations without a second GUI installation step.
2. The daemon runs a scheduled backup while no user is logged in; a logged-in
   tray observes the same run and cannot start a duplicate.
3. AC, network, SSID, metered, schedule, pause, and manual-override behavior is
   visible and correctly enforced.
4. Fresh remote setup creates the account, forced key, sudoers rule, fixed root,
   receiver, retention policy, and remote timer. A real receive privilege check
   succeeds; a `true`-only probe is not accepted.
5. The wizard requires and persists an initial retention policy before offering
   the first full backup. Conservative, Balanced, Space-saving, and Custom
   policies all produce the expected plan.
6. First backup refuses without the configured full-send consent; explicit full
   backup succeeds and applies the selected initial policy.
7. The next backup is incremental and its parent is selected by UUID.
8. Sender, receiver, finalization, and retention failures are reported as
   separate stages and surfaced through CLI, GUI, tray, journal, and history.
9. Kill sender, receiver, and SSH at every transaction stage. Retrying produces
   no corrupt or duplicate final snapshot.
10. Invalid protocol fields cannot escape the fixed remote root or execute a
    shell command. The backup key cannot obtain a shell, run arbitrary Btrfs,
    forward a port, or delete an arbitrary completed snapshot.
11. Local destination, SSH destination, zstd negotiation, bandwidth limiting,
    non-default SSH port, restrictive parent mount permissions, separate local
    Btrfs filesystems, restore, bootstrap, and Dolphin invocation work through
    the same daemon API.
12. A changed remote host key, protocol mismatch, invalid retention policy, or
    missing network/power condition fails clearly before destructive work.

Only after these tests pass should feature work add new UI affordances. The
existing UI remains throughout; it is simply no longer allowed to bypass the
local daemon or the canonical remote protocol.
