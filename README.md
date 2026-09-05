# btrfs-remote-backup

Incremental Btrfs backups to a remote host over SSH, or to a locally attached
Btrfs disk. Local read-only snapshots are sent with `btrfs send | btrfs receive`,
and tiered retention thins old snapshots automatically.

The long-term goal is a Time-Machine-like experience on KDE Plasma: a background
service plus a native system-tray applet and a restore browser. See
[`DESIGN.md`](DESIGN.md) for the full plan.

**Current status: milestone M0** — the shell script has been ported to a Python
package with a proper CLI. The daemon, tray applet and restore UI come in M1–M5.

## Installation

Requires Python 3.11+ and `btrfs-progs`. Optional: `zstd` (compressed transfer),
`pv` (bandwidth limiting).

```bash
pip install .
# or, for development:
pip install -e '.[dev]'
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

### Scheduling

Until the M1 daemon lands, use a systemd timer or cron:

```
0 * * * * /usr/bin/btrfs-remote-backup backup --quiet
```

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
`btrfs` as root. Either allow `sudo -n btrfs` for that user, or — recommended —
install an allow-listed helper and point `destination.helper` at it, with the
key locked down in `authorized_keys`:

```
command="/usr/local/sbin/btrfs-remote-backup-helper",no-port-forwarding,no-pty ssh-ed25519 AAAA...
```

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
pytest          # 112 tests, no root or btrfs required
ruff check .
```

Tests fake all subprocess execution, so the full backup flow — including
rollback, retention and parent selection — runs on any machine.

## Licence

GPL-3.0-or-later.
