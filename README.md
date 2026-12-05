# btrfs-remote-backup

A Time-Machine-like backup tool for KDE Plasma, built on Btrfs.

Read-only snapshots of your subvolumes are sent with `btrfs send | btrfs
receive` to a remote host over SSH (usually a Raspberry Pi) or to a locally
attached Btrfs disk. Only changed blocks travel after the first backup.
Old snapshots are thinned automatically — hourly for a day, then daily,
weekly, monthly and yearly.

It consists of three parts:

- **a background service** that runs scheduled backups;
- **a system-tray applet** for KDE Plasma showing status and offering one-click
  backup, restore and pause, plus a setup wizard, settings, a restore browser
  and a status window;
- **a command-line interface** with the same features, for servers and scripting.

Restoring is a first-class operation: browse any snapshot as a file tree and pull
back individual files (also from Dolphin's context menu, "Restore previous
versions…"), restore a whole subvolume, or rebuild a machine from a live ISO
(see [`docs/bare-metal-restore.md`](docs/bare-metal-restore.md)). The interface
is available in English and German.

## Overview

```mermaid
flowchart LR
    subgraph pc["Your computer"]
        clients["Tray applet, Plasma widget,<br/>Dolphin menu, command line"]
        timer["systemd timer<br/>(hourly by default)"]
        daemon["Background service<br/>btrfs-remote-backup-daemon"]
        subvols[("Btrfs subvolumes<br/>/, /home, …")]
        snaps[("Local snapshots<br/>(snapshot_base)")]
        clients -- "D-Bus, polkit" --> daemon
        timer -- "D-Bus" --> daemon
        daemon -- "1. read-only snapshot" --> snaps
        subvols -. "of" .-> snaps
    end
    subgraph host["Backup host, e.g. a Raspberry Pi"]
        receiver["Receiver<br/>(account btrfs-backup)"]
        backups[("Backups")]
        prune["Daily prune timer"]
        receiver --> backups
        prune -. "thins" .-> backups
    end
    disk[("Local Btrfs disk<br/>below /mnt, /media, /run")]
    snaps -- "2. btrfs send over SSH,<br/>only changed blocks" --> receiver
    snaps -- "or 2. btrfs send to a disk" --> disk
    backups -- "restore: files, a subvolume,<br/>a whole machine" --> daemon
```

The service is the only part that takes snapshots, sends and deletes them; the
tray, the command line and the timer only ask it to. After each run it thins
the local snapshots; on the backup host the prune timer thins the backups.

## Screenshots

Main window
![Main window.png](docs/img/Main%20window.png)

Restore files
![Restore browser.png](docs/img/Restore%20browser.png)

Local and remote snapshot history
![Snapshot browser.png](docs/img/Snapshot%20browser.png)

## Installation

### Packages

Ready-made packages for Debian 13, Ubuntu 24.04 and 26.04, and Fedora:

- **[Latest release](https://github.com/euku/btrfs-remote-backup/releases/latest)**
- **[Nightly build](https://github.com/euku/btrfs-remote-backup/releases/tag/nightly)**:
  built from every change to `main` and tested only by CI. Its version is a
  pre-release of the next release (`0.1.0~git…`), so a later nightly build
  and the release install as upgrades.

Download both files for your distribution, `btrfs-remote-backup` (service,
timer, command line) and `btrfs-remote-backup-gui` (tray applet, Plasma
widget, Dolphin menu; leave it out on a server), then install them:

```bash
# Debian, Ubuntu (pick the files ending in _debian-13, _ubuntu-24.04 or _ubuntu-26.04)
sudo apt install ./btrfs-remote-backup_*_ubuntu-24.04.deb ./btrfs-remote-backup-gui_*_ubuntu-24.04.deb

# Fedora
sudo dnf install ./btrfs-remote-backup-*.noarch.rpm
```

Installing enables nothing; enable the service as shown below. For updates,
install the newer files the same way. See [Updating and
removing](#updating-and-removing) for what an update or a removal keeps.

### From source

Requires Python 3.11+ and `btrfs-progs`. Optional: `zstd` (compressed transfer),
`pv` (bandwidth limiting), `rsync` (permission-preserving restores).

From a source checkout:

```bash
sudo ./install.sh                # install
sudo ./install.sh --uninstall    # remove again
```

This installs the program, the background service and timer, the tray applet
and an example config at `/etc/btrfs-remote-backup/config.toml`. Then enable
the service:

```bash
sudo systemctl enable --now btrfs-remote-backup-daemon.service
```

An installation made with `install.sh` takes precedence over a package, so run
`sudo ./install.sh --uninstall` before switching to packages; configuration
and state are kept.

## Configuration

Run the setup wizard:

```bash
sudo btrfs-remote-backup setup         # on the command line
sudo btrfs-remote-backup setup --gui   # graphical wizard
```

Or edit `/etc/btrfs-remote-backup/config.toml` by hand.
[`data/config/config.example.toml`](data/config/config.example.toml) documents
every option. The essentials are the `[[source]]` entries (which subvolumes to
protect) and the `[destination]` block (where they go):

```toml
[destination]
type = "ssh"                                          # or "local"
remote_path = "/mnt/backup-disk/btrfs-remote-backup"  # used for type = "ssh"
local_path  = "/mnt/usb-backup/btrfs-remote-backup"   # used for type = "local"
```

The service picks up an edited file without a restart.

Good to know:

- **Nested subvolumes are not included.** In a snapshot a nested subvolume
  appears as an empty directory. To back it up, add it as a `[[source]]` of
  its own.
- **A local backup disk must be mounted below `/mnt`, `/media` or `/run`**
  (so `/run/media/<user>` works). The service is sandboxed and can write
  nowhere else. To use another location, run
  `sudo systemctl edit btrfs-remote-backup-daemon` and add
  `[Service]` / `ReadWritePaths=/srv/backup-disk`.
- **Language.** `language = "auto" | "en" | "de"` at the top of `config.toml`,
  in **Settings → Schedule & Behaviour → Language**, or with
  `sudo btrfs-remote-backup language de`. `auto` follows your locale.

## The first backup

There is nothing on the destination yet, so the first run needs a *full* send.
By default (`allow_full_send = "ask"`) the tool does not start one on its own,
so that a lost incremental parent never triggers an unnoticed
multi-hundred-gigabyte transfer. Start it deliberately:

```bash
sudo btrfs-remote-backup backup --full
```

After that, backups are incremental and run on schedule.

## Usage

```bash
btrfs-remote-backup check                 # validate config, test the destination
btrfs-remote-backup config                # show the effective configuration
sudo btrfs-remote-backup backup           # back up all enabled sources
sudo btrfs-remote-backup backup home      # back up one source
sudo btrfs-remote-backup backup --dry-run # show what would happen, change nothing
btrfs-remote-backup list                  # snapshots on both sides
btrfs-remote-backup status                # destination space and recent runs
sudo btrfs-remote-backup prune            # apply retention without backing up
```

Exit codes: `0` success, `1` a backup failed, `2` another run is in progress,
`3` configuration error.

The tray applet (`btrfs-remote-backup-tray`, started automatically at login)
shows whether backups are idle, running or failing, warns when the last
successful backup is more than two days old, and offers Back Up Now, Cancel,
Pause, Restore, History, Setup and Settings. The **Status & Overview** window
shows the free space on the destination, live progress of a running backup
(with pause, resume and cancel) and the history of past runs.

Starting a backup is allowed for every logged-in user; restoring and changing
settings ask for an administrator password (polkit).

### Restoring

```bash
btrfs-remote-backup snapshots home                    # what is available
btrfs-remote-backup browse home 2026-09-05_12-00-00   # look inside one
btrfs-remote-backup browse home 2026-09-05_12-00-00 Documents
btrfs-remote-backup restore home 2026-09-05_12-00-00 Documents/report.txt
sudo btrfs-remote-backup restore-subvolume home 2026-09-05_12-00-00
sudo btrfs-remote-backup bootstrap /mnt/new-root      # bare metal, from a live ISO
```

`restore` never overwrites your files by default: it copies into
`~/Restored <snapshot>/`. Pass `--target` to choose a location or `--overwrite`
to restore in place. Owners, permissions, ACLs, extended attributes and
hardlinks are kept. `restore-subvolume` creates `<snapshot>-restored` next to
the local snapshots.

Most people will use the GUI instead: in Dolphin, right-click a file or folder
and choose **Restore previous versions…**. The restore browser opens at that
location; pick a snapshot, select files and restore them, or **Preview** a
single file first.

### Scheduling

The `[schedule]` section of the config decides when backups run (hourly by
default). The service keeps the systemd timer in line with it, so you never
enable the timer yourself. A run missed while the machine was off happens at
the next boot. By default runs are skipped on battery and on metered
connections. Pausing backups in the tray skips scheduled runs until you resume.

```bash
systemctl list-timers btrfs-remote-backup.timer
```

### Logs

Every part of the tool logs to the systemd journal:

```bash
journalctl -u btrfs-remote-backup-daemon        # the backup service
journalctl -t btrfs-remote-backup               # the command line tool
journalctl -t btrfs-remote-backup-tray          # tray applet and GUI windows
journalctl MESSAGE_ID=6b1f2c3a9d7e4f8a8c5b0e2d4a7f9c13   # every user action
```

On the backup host: `journalctl -t btrfs-remote-backup-receiver`. Seeing other
users' and system entries requires root or membership in the `systemd-journal`
group.

## Remote setup

For an SSH destination, setup prepares the backup host once through an
administrator SSH account (one with passwordless `sudo`, or `root`):

```bash
sudo btrfs-remote-backup setup \
  --type ssh --admin administrator --host backup.example \
  --path /mnt/backup-disk/btrfs-remote-backup \
  --retention-preset balanced
```

In the GUI the same wizard is under **Settings → Destination → Run Remote
Setup Wizard…**. The destination path's parent directory must be on a Btrfs
filesystem, and the backup host needs `btrfs-progs`. Setup checks this first
and explains what is missing.

On the backup host, setup creates a dedicated `btrfs-backup` account whose SSH
key can do nothing but talk to a small receiver program. It cannot open a
shell, run commands, or delete backups of its choosing. Setup also installs a
daily prune timer, which never deletes a source's newest backup.

To remove it again, run `uninstall-btrfs-remote-backup.sh` from the
`btrfs-backup` account's home directory with `sudo` (`--remove-user` also
deletes the account; `UNINSTALL.txt` next to it explains the details). Backup
data is never deleted.

When an update of this tool needs a newer receiver, `check` and the backup
report it; run the remote setup again.

**Security note:** SSH protects data in transit, but Btrfs send streams are not
encrypted. Use LUKS on the backup disk to protect data at rest.

## Building packages

The packaging lives in `debian/` (Debian, Ubuntu) and
`packaging/rpm/btrfs-remote-backup.spec` (Fedora). The GitHub workflow
*Packages* builds, lints, test-installs and removes them on every push, and
publishes them: a push to `main` as the nightly build, a tag `v<version>` as a
release. [`packaging/README.md`](packaging/README.md) explains the details and
how to build them locally.

## Development

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev,gui]'
.venv/bin/pytest                         # unit tests; no root, btrfs, D-Bus or display
.venv/bin/ruff check .
python -m btrfs_remote_backup.cli --help # run the CLI from source
tests/systemtests/run-vm.sh              # end-to-end tests in a disposable QEMU VM
```

Start with [`AGENTS.md`](AGENTS.md): it describes the architecture, the rules
that must not be broken, the remote protocol, the security model, translations
and the testing conventions. [`tests/SYSTEM-TESTS.md`](tests/SYSTEM-TESTS.md)
covers the system tests.

## Updating and removing

What happens to the parts of an installation made from the packages:

| | Update | Remove (`apt remove`, `dnf remove`) | `apt purge` |
|---|---|---|---|
| Background service | keeps running and is restarted with the new version | stopped | – |
| Enabled service and timer | stay enabled | deb: stay enabled for a reinstallation; rpm: disabled | links removed |
| Configuration `/etc/btrfs-remote-backup/` | kept | kept | **deleted** (a backup host's `receiver.conf` stays) |
| State `/var/lib/btrfs-remote-backup/` (history, SSH key) | kept | kept | **deleted** |
| Schedule `/etc/systemd/system/btrfs-remote-backup.timer.d/` | kept | kept | **deleted** |
| Local snapshots (`snapshot_base`) | kept | kept | kept |
| Backups on a local disk or the backup host | untouched | untouched | untouched |
| Account `btrfs-backup` and prune timer on the backup host | untouched | untouched | untouched |

Fedora has no purge: delete the three directories by hand if you no longer
need them. Removing and purging print what was left behind. Backups are never
deleted by a package; on the backup host, `uninstall-btrfs-remote-backup.sh`
(see [Remote setup](#remote-setup)) removes the receiver and, with
`--remove-user`, the account. After a purge, the SSH key is gone: run the
remote setup again before the next backup.

## Licence

MIT, see [`LICENSE`](LICENSE).
