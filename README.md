# btrfs-remote-backup

A Time-Machine-like backup tool for KDE Plasma, built on Btrfs.

Read-only snapshots of your subvolumes are sent with `btrfs send | btrfs
receive` to a remote host over SSH or to a locally attached Btrfs disk. Only
changed blocks travel after the first backup. Old snapshots are thinned
automatically — hourly for a day, then daily, weekly, monthly and yearly.

It consists of three parts:

- **a background service** that runs scheduled backups and exposes a D-Bus API;
- **a system-tray applet** for KDE Plasma showing status and offering one-click
  backup, restore and pause;
- **a command-line interface** with full parity, for servers and scripting.

Restoring is a first-class operation: browse any snapshot as a file tree and pull
back individual files, restore a whole subvolume, or rebuild a machine from a
live ISO (see [`docs/bare-metal-restore.md`](docs/bare-metal-restore.md)).

Includes a first-run setup wizard (`btrfs-remote-backup setup`), KDE Dolphin
context menu integration ("Restore previous versions…"), Plasma applet variant,
and an English and German interface (see [Language](#language)).

## Installation

Requires Python 3.11+ and `btrfs-progs`. Optional: `zstd` (compressed transfer),
`pv` (bandwidth limiting), `rsync` (permission-preserving restores). Restoring
single files from an SSH destination needs GNU `tar` on both machines.

```bash
sudo ./install.sh
```

This installs the Python package, the systemd units, the D-Bus policy, the
polkit actions and the tray applet's desktop/autostart files, and drops an
example config at `/etc/btrfs-remote-backup/config.toml`. Uninstall with
`sudo ./install.sh --uninstall`.

For the CLI only, or for development:

```bash
pip install .              # CLI + daemon
pip install '.[gui]'       # also the tray applet (PyQt6)
pip install -e '.[dev]'    # development, with pytest and ruff
```

## Configuration

Run the setup wizard. If `/etc/btrfs-remote-backup/config.toml` is missing, setup
creates it from `config.example.toml`. If that file already exists, including
the unmodified example installed by `install.sh`, setup uses its destination
and retention instead of failing for a missing `--host`:

```bash
sudo btrfs-remote-backup setup         # CLI mode
sudo btrfs-remote-backup setup --gui   # GUI mode
```

For automation, provide the destination flags explicitly, for example:

```bash
sudo btrfs-remote-backup setup --type local --path /mnt/backup \
  --retention-preset balanced
```

Or copy and edit the configuration file manually:

```bash
sudo mkdir -p /etc/btrfs-remote-backup
sudo cp data/config/config.example.toml /etc/btrfs-remote-backup/config.toml
sudo editor /etc/btrfs-remote-backup/config.toml
```

The example file documents every option. The essentials are the `[[source]]`
entries (which subvolumes to protect) and the `[destination]` block (where they
go). [`data/config/config.example.toml`](data/config/config.example.toml) is the
full schema.

A snapshot never includes nested subvolumes. In the local snapshot a nested
subvolume appears as an empty directory, and the backup does not contain it at
all. To back up a nested subvolume, add it as a `[[source]]` of its own.

The daemon picks up an edited file without a restart: the next status poll,
backup or restore request reloads it while no backup is running, and a changed
destination is checked again right away. A file that fails to load is logged
and the previous configuration stays in use.

The destination path has one key per destination type: `remote_path` is used
when `type = "ssh"` and `local_path` when `type = "local"`. Both may be set, so
switching the type keeps the other path. The former single `path` key is no
longer accepted; rename it to the key matching your `type`:

```toml
[destination]
type = "ssh"
remote_path = "/mnt/backup-disk/btrfs-remote-backup"
local_path  = "/mnt/usb-backup/btrfs-remote-backup"   # optional, used for type = "local"
```

A local destination must be writable for the hardened daemon. Its unit
(`ProtectSystem=strict`) can write only below `/mnt`, `/media` and `/run`
(so `/run/media/<user>` works too). A disk mounted elsewhere is read-only for
the daemon, even though it runs as root. Mount it below one of those paths, or
allow it with `sudo systemctl edit btrfs-remote-backup-daemon`:

```ini
[Service]
ReadWritePaths=/srv/backup-disk
```

`btrfs-remote-backup check`, the connection test in the setup wizard and
settings, and the tray's destination status warn about a read-only destination
(restoring still works); a failing backup names the cause and the fix instead
of a bare `mkdir` error.

### Language

The CLI, the tray applet, all windows and notifications speak English or
German. The choice is stored in `config.toml`:

```toml
language = "auto"   # auto | en | de
```

`auto` (the default) picks German when the locale asks for German (`LANGUAGE`,
`LC_ALL`, `LC_MESSAGES` or `LANG`, in gettext's order) and English otherwise.
Change it in **Settings → Schedule & Behaviour → Language**, or on the command
line:

```bash
btrfs-remote-backup language            # show the current language
sudo btrfs-remote-backup language de    # store a language: auto, en or de
sudo btrfs-remote-backup setup --language de ...
```

Saved in the Settings window, the new language applies to the tray at once
and to every window opened afterwards (windows that are already open keep
theirs until they are reopened); a change made with the CLI reaches a running
tray when it is started next. `language <x>` rewrites `config.toml` the same
way the Settings window does, so comments in the file are not kept. The configuration file is root-only, so an
unprivileged CLI asks the running daemon for the setting and falls back to the
locale when the daemon is not reachable. Log messages, the audit trail and the
run history always stay English, so journal entries read the same for everyone.
The `.desktop` files, the Dolphin service menu, the Plasma applet, polkit
prompts and KDE notification settings come with German texts that follow the
desktop language rather than `config.toml`; the remote receiver on the backup
host stays English.

## Usage

```bash
btrfs-remote-backup setup                 # first-run onboarding wizard
btrfs-remote-backup check                 # validate config, test the destination
btrfs-remote-backup config                # show the effective configuration
sudo btrfs-remote-backup backup           # back up all enabled sources
sudo btrfs-remote-backup backup home      # back up one source
sudo btrfs-remote-backup backup --dry-run # show what would happen, change nothing
sudo btrfs-remote-backup backup --full    # allow/force a full send
btrfs-remote-backup list                  # snapshots on both sides
btrfs-remote-backup status                # destination space and recent run history
sudo btrfs-remote-backup prune            # apply retention without backing up
sudo btrfs-remote-backup language de      # interface language: auto, en or de
```

Exit codes: `0` success, `1` a backup failed, `2` another run holds the lock,
`3` configuration error.

While `backup` waits for the daemon it shows the same progress as the status
window, on stderr: a line per step, then the bytes sent, the share done and
the remaining time (see below), the speed and, for a local destination, the
rate written to disk, each for the last second, plus the elapsed time:

```text
Backing up home — full send: btrfs send /mnt/btrfs_snapshots/home/… | btrfs receive …
  Sent: 12.4 GB   Progress: 41% of about 30.2 GB   Remaining: about 28:40   Speed: 0 B/s   Written to disk: 10.6 MB/s   Elapsed: 21:07
```

**Share done and remaining time.** `btrfs send` does not know in advance how
much it will send. When a transfer starts, the daemon therefore runs the same
`btrfs send` (same snapshot, same incremental parent) a second time with
`--no-data`, alongside the real one. That stream contains all metadata but
replaces each file write with the length of the extent, so its size plus
those lengths is the size of the real stream. This works for full and
incremental sends alike and is not affected by other snapshots or nested
subvolumes, unlike disk usage figures such as `btrfs filesystem du`, which
cannot tell what an incremental send transfers. It reads metadata only and
usually finishes long before the transfer; until then the progress reads
"estimating size…".

- The share is that of the uncompressed send stream, so with compression it
  does not match the bytes sent over the network. It stops at 99% if the
  estimate turns out short.
- The remaining time uses the average rate of the last minute. It is an
  estimate: many small files or a disk that slows down make it drift. It is
  hidden while the transfer is paused.
- If the estimate fails, the backup runs as before, just without a share or
  remaining time. The daemon logs the estimate and the real stream size
  (`journalctl -u btrfs-remote-backup-daemon`).

On a terminal the figures are one line updated every second. Redirected to a
file or pipe they are printed every 10 seconds instead. `--quiet` hides them.

### Restoring

```bash
btrfs-remote-backup snapshots home                    # what is available
btrfs-remote-backup browse home 2026-09-05_12-00-00   # look inside one
btrfs-remote-backup browse home 2026-09-05_12-00-00 Documents
btrfs-remote-backup restore home 2026-09-05_12-00-00 Documents/report.txt
sudo btrfs-remote-backup restore-subvolume home 2026-09-05_12-00-00
sudo btrfs-remote-backup bootstrap /mnt/new-root      # bare metal, from a live ISO
```

By default `restore` copies into `~/Restored <snapshot>/` rather than
overwriting the originals; pass `--target` to choose a location or `--overwrite`
to restore in place. Owners, permissions, ACLs, extended attributes, hardlinks
and holes in sparse files are kept. `restore-subvolume` creates
`<snapshot>-restored` next to the local snapshots, also while the local
snapshot of that name still exists. Most people will use the GUI browser or Dolphin service menu instead.

On an SSH destination, browsing and file restores go through the receiver:
each directory is listed on the backup host, and only the selected files or
folders are transferred (as a tar stream), never the whole snapshot. This needs
receiver 1.3.0 or newer; with an older one, run the remote setup again. A
whole subvolume is still restored with `btrfs send`. Through the daemon (GUI,
Dolphin), the default `Restored <snapshot>` folder is created in the calling
user's home and owned by them.

In Dolphin, right-click a file or folder and choose **Restore previous
versions…** (it runs `btrfs-remote-backup-tray --restore PATH`). The restore
browser opens on its own, without a second tray icon, at the source that backs
the path up: a folder shows its content, a file is selected in its folder.
Picking another snapshot keeps the folder you are in. When that folder is not
in the snapshot you pick (it is newer), the browser shows the nearest folder
above it that is, and returns to it in the next snapshot that has it. Symlinks
are listed as links, never followed.

In the restore browser, a click on a column header sorts by that column
(sizes and dates by value), a second click reverses it, and a third returns to
the default order; folders stay above files, as in Dolphin. A "Loading…" hint
shows while a folder or snapshot list is fetched. With exactly one file
selected, **Preview** restores a copy into a private folder below
`~/.cache/btrfs-remote-backup/preview/` (not `/tmp`, which the daemon cannot
share) and opens it with the default application. Like any restore it needs
administrator authorization; previews older than a day are removed when the
next one is made.

### Scheduling

The `[schedule]` section of the config decides when backups run; the systemd
timer only carries it out. The daemon brings the timer in line with it when it
starts, when setup writes the first configuration, and whenever the schedule
changes (from the GUI or by editing the file): it writes the timer's
`OnCalendar` drop-in, then enables the timer, or disables it for
`mode = "manual"`. You do not enable the timer yourself. To check it:

```bash
systemctl list-timers btrfs-remote-backup.timer
btrfs-remote-backup check     # fails when a schedule is set but the timer is off
```

If the daemon cannot update the timer, the status window and the tray tooltip
show "Automatic backups are off" with the reason, and the daemon journal has
the details. Restarting the daemon tries again.

It defaults to hourly with `Persistent=true`, so a run missed while the machine
was off happens at the next boot. Change the frequency from the GUI, or with
`[schedule]` in the config file. Runs are skipped on battery or on a metered
connection unless you turn those conditions off. Pausing backups does not
disable the timer; the daemon skips the runs.

### Background service and tray applet

```bash
sudo systemctl enable --now btrfs-remote-backup-daemon.service
btrfs-remote-backup-tray     # normally autostarted at login
```

The daemon owns `org.btrfs.RemoteBackup1` on the system bus; the tray applet is
a client. Actions are authorised with polkit: starting a backup is allowed for
any active session, restoring requires admin authentication, and changing
settings requires admin. Adjust
`/usr/share/polkit-1/actions/org.btrfs.remotebackup.policy` to taste.

polkit is asked about the calling client (its bus name), so the rules apply to
whoever calls: a user logged in over SSH has no active session and is refused
unless they use `sudo` or the policy allows inactive sessions. If polkit cannot
answer, the request is refused; on a system without polkit start the daemon
with `--no-polkit` instead.

The daemon also starts before setup has run. Without
`/etc/btrfs-remote-backup/config.toml` it stays on the bus, reports the state
`setup-required` (the tray shows "Setup required") and refuses to back up. It
picks up the configuration as soon as setup writes it, with no restart needed.

The tray icon shows idle/running/warning/error, offers Back Up Now, Cancel,
Restore, History, Setup Wizard, Settings and Pause, and warns when the last successful backup
is more than two days old.

The **Status & Overview** window:

- At the top, below the destination check, it shows the space on the
  destination's backup filesystem: size, used (with percentage) and
  available, and how long ago it was checked. The figures are `Device size`,
  `Used` and `Free (estimated)` of `btrfs filesystem usage`, which, unlike
  `df`, takes the RAID profiles and unallocated space into account. Size and
  used count raw device bytes (twice the data with RAID1), available is
  what still fits as data. An SSH destination's receiver (1.4.0 or newer)
  reports them at the end of every request; a local destination is measured
  after each check, listing, backup and prune. The figures are cached in
  `destination-space.json` next to the state database, so they are shown
  even when the destination is offline. `btrfs-remote-backup status` prints
  the same line above the run history.
- While a backup runs, it shows the bytes sent, the share done and the
  remaining time (estimated as described for the CLI above; the progress bar
  fills once the size is known), the speed and the elapsed time. A chart plots the speed over the last 60 seconds, with a time axis
  and a speed axis, and it advances once per second. The figures are those
  of the last second, not an average.
  - A transfer that is stuck shows a speed of 0.
  - After 30 seconds without any data, the window warns that the connection
    may be stalled.
- For a **local destination** the window also shows **Written to disk**,
  the rate at which data actually reaches the destination disk, and the
  chart plots that rate. The transfer speed alone is misleading there:
  `btrfs receive` first writes into the system's write cache, so the stream
  races ahead until the cache is full and then stops (speed 0) while a slow
  disk, typically on USB, catches up. The disk rate stays steady, and it
  keeps showing the remaining write-back after the stream has ended, while
  the snapshot is finalized. A disk that is still writing does not count as
  stalled. During the transfer the tray tooltip shows the disk rate too.
  - The daemon measures what its own processes write to the disk, from the
    `io.stat` of its cgroup (the unit sets `IOAccounting=yes`). Btrfs
    metadata written back by kernel threads is partly not attributed, so
    the figure can be up to about 10 % below the device's total.
  - Without cgroup I/O accounting (for example `--oneshot` outside the
    service) it uses the device's write counter, which includes other
    writers to the same disk.
  - An SSH destination's disk is not visible to the client. There the window
    shows the stream rate only.
- **Cancel Backup** stops the run immediately. The running `btrfs send |
  receive` pipeline is terminated and the partial snapshot is rolled back.
  The run is recorded as `cancelled`, not as a failure.
- **Pause Backup** holds the transfer without aborting it. No data is sent
  until you press **Resume Backup**, and the transfer then continues where it
  stopped.
- While no backup runs, the window offers **Pause/Resume Automatic Backups**
  for the schedule instead.
- The window checks the backup service every second. If the service crashes
  or stops responding, the window reports it and offers to restart it.
- A run that a crashed service left behind is marked `interrupted` the next
  time the service starts.
- **Recent Backup Runs** lists every run, including failed and cancelled
  ones, with the amount of data transferred (the size of the send stream, also
  for a run that failed or was cancelled part-way) and how long the run took.
  `btrfs-remote-backup status` shows the same columns. Runs recorded before
  this column existed show `—`.

**Snapshot History** lists the snapshots that exist, per source, and shows
whether each one is kept locally and/or on the destination. It is the GUI
counterpart of `btrfs-remote-backup list`.

**Settings** shows the values from `/etc/btrfs-remote-backup/config.toml`.
- That file is readable only by root, so the window reads it through the
  backup service.
- If neither works, the window says so and disables saving. Otherwise
  saving would overwrite your configuration with default values.
- Switching the destination type switches the path field between
  `remote_path` and `local_path`.
- Closing the window with unsaved changes asks whether to save them,
  discard them, or keep editing.

The GUI remembers the size and position of every window and the column widths
of every table in `~/.config/btrfs-remote-backup/gui-state.ini`, and restores
them the next time it starts. On Plasma Wayland the compositor places the
windows itself, so only their size is restored there.

### Logs

Every part of the tool logs to the systemd journal; none of them writes a log
file. Reading other users' and system entries requires root or membership in
the `systemd-journal` group:

```bash
journalctl -u btrfs-remote-backup-daemon        # the backup service
journalctl -u btrfs-remote-backup.service       # the scheduled trigger
journalctl -t btrfs-remote-backup               # the command line tool
journalctl -t btrfs-remote-backup-tray          # tray applet and GUI windows
journalctl -t btrfs-remote-backup-auth-helper   # privileged GUI helper (pkexec)
journalctl MESSAGE_ID=6b1f2c3a9d7e4f8a8c5b0e2d4a7f9c13   # every user action
```

Every action that changes something, from the command line or the GUI, is
logged as a *user action* with the user who asked for it and the outcome.
That covers starting, cancelling or pausing backups, restores, saved settings,
schedule and retention changes, prunes, SSH key generation, remote setup and
privileged file writes. `-q` only quiets the terminal; the journal still gets
the record. Add `-o verbose` to see structured fields such as `BRB_ACTION` and
`BRB_ACTOR`.

On the backup host, the receiver logs what it received, pruned or refused:
`journalctl -t btrfs-remote-backup-receiver`.

### The first backup

There is nothing on the destination yet, so the first run needs a *full* send.
By default (`allow_full_send = "ask"`) the tool refuses to start one implicitly
and tells you so — this prevents an unnoticed multi-hundred-gigabyte transfer
when an incremental parent merely went missing. Start it deliberately:

```bash
sudo btrfs-remote-backup backup --full
```

## Remote setup

The normal setup flow provisions the destination once through an administrator
SSH account. It uploads the packaged receiver and runs the installer with the
selected destination path and initial retention policy:

```bash
sudo btrfs-remote-backup setup \
  --type ssh --admin administrator --host backup.example \
  --path /mnt/backup-disk/btrfs-remote-backup \
  --retention-preset balanced
```

Run interactively, `btrfs-remote-backup setup` asks for exactly these
parameters and shows values guessed from the system (the administrator's user
name, the SSH port, the backup account name, and the private key of the current
user under `~/.ssh/`, for example `~/.ssh/id_ed25519`). The administrator is
given as a user name — the host is the one already asked for. The same guided
flow is available from the GUI: open **Settings → Destination → Run Remote
Setup Wizard…**, which provisions the receiver and then updates the current
configuration with the host, port, destination path and backup-user values that
worked for the setup. When `btrfs-remote-backup check` reports that the remote
setup is missing or broken (an invalid destination configuration, a failing
destination connection, or a missing configuration file), the status window
launches this wizard automatically.

Before anything is uploaded, simple preflight checks run over the
administrator connection: the SSH connection itself, root access (the
installer runs with root on the destination -- the administrator account
needs passwordless sudo, or use `root` as the administrator user),
`btrfs-progs`/`realpath` on the destination, and that the destination path's
parent directory exists on a Btrfs filesystem. A failure leads with the
highlighted root cause (e.g. `ROOT CAUSE: eugo@host: Permission denied
(publickey).`) plus hints, both in the wizard and on the command line.

The installer creates the dedicated `btrfs-backup` account, a root-owned
`/etc/btrfs-remote-backup/receiver.conf`, the retention file, the exact sudoers
rule, a forced SSH key, and the destination prune timer. Normal backup sessions
run `/usr/local/libexec/btrfs-remote-backup-receiver --stdio` with no remote
shell command. The receiver speaks the versioned `BRB/1` protocol and constructs
every destination path below the configured root; the client cannot select a
root, invoke Btrfs, or delete an arbitrary path. For file restores it may name a
path inside a finished, read-only snapshot, which the receiver only reads, and
never through a symlink that leads out of the snapshot. The sudoers rule keeps
`SSH_ORIGINAL_COMMAND`, so a remote command requested with the backup key is
seen and refused instead of being silently ignored. The receiver's prune, and
the daily prune timer on the backup host, never delete a source's newest
snapshot: it is the latest backup and the parent of the next incremental send,
even when the client has been offline longer than the policy covers.

For a source checkout, the same installer can be run by an administrator with
an explicitly supplied public key and receiver asset:

```bash
sudo ./remote/setup-remote.sh \
  --path /mnt/backup-disk/btrfs-remote-backup \
  --public-key-file /var/lib/btrfs-remote-backup/ssh/id_ed25519.pub
```

The receiver carries a version (`HELPER_VERSION` in
`remote/btrfs-remote-backup-helper`, bump it on every significant change). At
the start of each backup the application reads it from the `HELLO` response:
an outdated helper only produces a warning, while a helper below
`MINIMUM_HELPER_VERSION` (set in `core/remote.py` for critical or breaking
changes) stops the backup.

Setup also leaves `UNINSTALL.txt` and `uninstall-btrfs-remote-backup.sh` in the
home directory of the `btrfs-backup` account. Run the script with `sudo` to
remove the receiver, configuration, sudoers rule, prune timer and SSH key
(`--remove-user` also deletes the account). Backup data is never deleted.

Do not pipe an unreviewed script from the network into `sudo`. Existing remote
installations are intentionally not migrated; run setup again and perform an
explicit first full backup.

## Design notes

A few behaviours are deliberate and worth knowing about:

- **Incremental parents are matched by UUID**, comparing a local snapshot's
  `UUID` against the destination's `Received UUID` — the exact relation
  `btrfs send -p` requires. Directory names are treated as opaque labels, so
  recreating, renaming or restoring a snapshot never causes a mismatched parent.
- **No shell interpolation of paths.** Every command is built as an argument
  list, and remote commands are shell-quoted exactly once at the SSH boundary.
- **Retention is a pure function** over parsed timestamps and the SQLite
  inventory, with tiers from hourly to yearly. Deleting is always the last step,
  and the snapshot just created is never a candidate.
- **Send and receive are checked independently**, so a failing sender is
  distinguishable from a failing receiver in the logs. The stage that failed
  first is named first: a killed sender leaves the receiver with a truncated
  stream, and that is not reported as a receive error.
- **`flock` guards concurrent runs**, so the lock disappears with the process —
  no stale lock files and no PID reuse.
- **A full send is never implicit.** `allow_full_send` decides whether one may
  start, so a missing parent cannot silently trigger a multi-hundred-gigabyte
  transfer.
- **Finalization is verified.** A received subvolume cannot be renamed without
  losing `received_uuid`, so it is re-snapshotted read-only and the original
  deleted; the tool then confirms the UUID survived, because losing it would
  silently break every future incremental send.

## Building packages

Python artefacts:

```bash
pip install build
python -m build            # dist/*.whl and dist/*.tar.gz
```

Distribution packages are built with [fpm](https://fpm.readthedocs.io), which
turns the staged tree into a `.deb` or `.rpm` without maintaining two sets of
packaging metadata:

```bash
# One-time: fpm is a Ruby gem
sudo apt install ruby ruby-dev build-essential   # Debian/Ubuntu
sudo dnf install ruby ruby-devel gcc make        # Fedora
sudo gem install --no-document fpm

./packaging/build-package.sh deb    # dist/btrfs-remote-backup_0.1.0_all.deb
./packaging/build-package.sh rpm    # dist/btrfs-remote-backup-0.1.0-1.noarch.rpm
./packaging/build-package.sh all
```

The package installs the Python modules, the entry points, the systemd
units, the D-Bus and polkit policies, the desktop/autostart files and the
notification config. Its post-install step creates
`/etc/btrfs-remote-backup/config.toml` from the example on first install only,
so upgrades never overwrite a working configuration, and removal disables the
units.

Install and remove the result with the usual tools:

```bash
sudo apt install ./dist/btrfs-remote-backup_0.1.0_all.deb
sudo dnf install ./dist/btrfs-remote-backup-0.1.0-1.noarch.rpm
```

Note that the GUI dependency (PyQt6) is not expressed as a distribution
dependency, because the package name differs across distros. Install
`python3-pyqt6` (Debian/Ubuntu) or `python3-qt6` (Fedora) for the tray applet.

## Development

```bash
pytest                      # ~450 unit tests; no root, btrfs, D-Bus or display
pytest tests/unit-tests -k retention
ruff check .
```

Translations live in `po/`. Mark user-facing text with `_()` (or `N_()` for
module-level constants, translated where shown); errors that are also logged
are raised with `i18n.Translatable` so the journal stays English. Then:

```bash
python3 po/extract_pot.py          # refresh po/btrfs-remote-backup.pot
python3 po/extract_pot.py --check  # list messages po/de.po does not translate
python3 po/compile_mo.py           # rebuild the committed .mo
```

Unit tests fake all subprocess execution, so the full backup flow — including
rollback, retention and parent selection — runs on any machine. GUI logic is
kept in Qt-free modules (`gui/presenter.py` and the `format_*` helpers) so it is
testable without a display; the Qt classes are thin views over them. Likewise
the daemon's logic lives in `daemon/api.py`, since dbus-fast replaces decorated
method bodies and they cannot be called in-process.

The system tests run the product for real — Btrfs on loop devices, SSH to a
receiver installed by the remote setup, the hardened daemon under systemd with
polkit, restore and the Plasma tray — inside a disposable QEMU/KVM guest, so
the host is never modified. They need QEMU, `qemu-utils`, `dosfstools`,
`mtools` and access to `/dev/kvm`, but no `sudo`:

```bash
tests/systemtests/run-vm.sh            # tiers S1–S4, about 4 minutes once the image is cached
tests/systemtests/run-vm.sh --gui      # also S5, the tray on Plasma/Xvfb
```

[`tests/SYSTEM-TESTS.md`](tests/SYSTEM-TESTS.md) describes the tiers, the VM
and what belongs in which suite.

CI runs the unit suite on Python 3.12–3.14 plus ruff and shell linting on every
push. A separate workflow runs all system tests (S1–S5) in the VM on every
push and nightly.

## Licence

Not yet decided — no licence has been chosen for this project, so default
copyright applies and there are no usage or redistribution rights. If you intend
others to use or contribute to it, add a `LICENSE` file and set
`project.license` in `pyproject.toml`.
