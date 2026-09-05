# btrfs-remote-backup

Incremental Btrfs backups to a remote host over SSH, or to a locally attached
Btrfs disk. Local read-only snapshots are sent with `btrfs send | btrfs receive`,
and tiered retention thins old snapshots automatically.

The long-term goal is a Time-Machine-like experience on KDE Plasma: a background
service plus a native system-tray applet and a restore browser. See
[`DESIGN.md`](DESIGN.md) for the full plan.

**Current status: milestones M0–M3 complete** — core library and CLI (M0), the
background service with a D-Bus API and systemd timers (M1), the KDE tray applet
(M2), and restore including a snapshot browser (M3). The setup wizard and distro
packaging (M4–M5) are still to come.

## Installation

Requires Python 3.11+ and `btrfs-progs`. Optional: `zstd` (compressed transfer),
`pv` (bandwidth limiting), `sshfs` (browsing remote snapshots), `rsync`
(permission-preserving restores).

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

```bash
sudo mkdir -p /etc/btrfs-remote-backup
sudo cp data/config/config.example.toml /etc/btrfs-remote-backup/config.toml
sudo editor /etc/btrfs-remote-backup/config.toml
```

The example file documents every option. The essentials are the `[[source]]`
entries (which subvolumes to protect) and the `[destination]` block (where they
go). See `DESIGN.md` §5 for the full schema.

## Usage

```bash
btrfs-remote-backup check                 # validate config, test the destination
btrfs-remote-backup config                # show the effective configuration
sudo btrfs-remote-backup backup           # back up all enabled sources
sudo btrfs-remote-backup backup home      # back up one source
sudo btrfs-remote-backup backup --dry-run # show what would happen, change nothing
sudo btrfs-remote-backup backup --full    # allow/force a full send
btrfs-remote-backup list                  # snapshots on both sides
btrfs-remote-backup status                # recent run history
sudo btrfs-remote-backup prune            # apply retention without backing up
```

Exit codes: `0` success, `1` a backup failed, `2` another run holds the lock,
`3` configuration error.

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
to restore in place. Most people will use the GUI browser instead.

### Scheduling

The systemd timer does the scheduling:

```bash
sudo systemctl enable --now btrfs-remote-backup.timer
systemctl list-timers btrfs-remote-backup.timer
```

It defaults to hourly with `Persistent=true`, so a run missed while the machine
was off happens at the next boot. Change the frequency from the GUI, or with
`[schedule]` in the config file. Runs are skipped on battery or on a metered
connection unless you turn those conditions off.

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

The tray icon shows idle/running/warning/error, offers Back Up Now, Cancel,
Restore, History, Settings and Pause, and warns when the last successful backup
is more than two days old.

### The first backup

There is nothing on the destination yet, so the first run needs a *full* send.
By default (`allow_full_send = "ask"`) the tool refuses to start one implicitly
and tells you so — this prevents an unnoticed multi-hundred-gigabyte transfer
when an incremental parent merely went missing. Start it deliberately:

```bash
sudo btrfs-remote-backup backup --full
```

## Remote setup

The destination must be a Btrfs filesystem, and the SSH user needs to run
`btrfs` as root. Either allow `sudo -n btrfs` for that user, or — strongly
recommended — install the allow-listed helper:

```bash
# on the backup host
sudo install -m755 remote/btrfs-remote-backup-helper /usr/local/sbin/
sudo sed -i 's|^BACKUP_ROOT=.*|BACKUP_ROOT="/mnt/backup-disk/btrfs-send-laptop"|' \
    /usr/local/sbin/btrfs-remote-backup-helper
```

Then lock the backup key to it in `~/.ssh/authorized_keys`:

```
command="/usr/local/sbin/btrfs-remote-backup-helper",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty ssh-ed25519 AAAA...
```

and set `helper = "/usr/local/sbin/btrfs-remote-backup-helper"` under
`[destination]`. The key can then only run a fixed verb set on paths under
`BACKUP_ROOT` — no shell, even if the laptop is compromised. The helper parses
`SSH_ORIGINAL_COMMAND` itself rather than with `eval`, and rejects shell
metacharacters; `tests/test_remote_helper.py` covers those cases.

## What changed versus the original shell script

The behaviour is the same, but several correctness and safety issues were fixed
during the port:

- **Parents are matched by UUID**, comparing the local subvolume `UUID` against
  the destination's `Received UUID`. The script compared directory *names*, which
  breaks silently whenever a snapshot is recreated, restored or renamed — and
  matching names can refer to completely unrelated subvolumes.
- **No shell interpolation of paths.** Every command is an argument list, and
  remote commands are quoted exactly once at the SSH boundary, closing a command
  injection hole.
- **Retention is computed from parsed timestamps**, not by re-parsing directory
  names with `sed`/`date`, and it gained hourly/monthly/yearly tiers. The logic
  is a pure function, so it is unit-tested.
- **Both ends of the pipeline are checked separately**, so a failing `send` is
  distinguishable from a failing `receive`.
- **`flock` instead of a PID file**, so stale locks, PID reuse and the "kill
  anything older than 24 h" heuristic all disappear.
- **Full sends are a policy**, replacing the `is_full_send_enforced` TODO.
- **Finalization is verified**: after the receive-and-rename dance, the tool
  confirms `received_uuid` survived, since losing it would silently break every
  future incremental send.
- Local disk destinations are supported properly (the script had this as a
  commented-out `eval`), and a SQLite inventory records snapshots and run history.

The original script is kept at `btrfs-remote-backup.sh` for reference.

## Development

```bash
pytest          # 265 tests, no root, btrfs, D-Bus or display required
ruff check .
```

Tests fake all subprocess execution, so the full backup flow — including
rollback, retention and parent selection — runs on any machine. GUI logic is
kept in Qt-free modules (`gui/presenter.py` and the `format_*` helpers) so it is
testable without a display; the Qt classes are thin views over them. Likewise
the daemon's logic lives in `daemon/api.py`, since dbus-fast replaces decorated
method bodies and they cannot be called in-process.

Architecture, the D-Bus API and the remaining roadmap are described in
[`DESIGN.md`](DESIGN.md).

## Licence

GPL-3.0-or-later.
