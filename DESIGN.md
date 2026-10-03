# `btrfs-remote-backup` — architecture and setup redesign

**Status: proposed replacement for the current architecture**

The current implementation has accumulated too many independently configurable
pieces: a daemon, D-Bus, polkit, a tray application, a TOML schema with several
remote modes, a sudo rule, a forced SSH command, and a helper that tries to
infer how it was installed. That is the opposite of what a backup program
should do. A backup must have one well-defined path from source to destination,
and it must fail before transferring data when that path is not valid.

This design deliberately starts over at the boundary between the local client
and the remote host. The first implementation target is a boring, dependable
CLI and two systemd units. A GUI can be added later as a thin client, but it is
not part of the trusted backup path.

## 1. Goals and non-goals

### Goals

* A fresh installation has one normal setup command and one working remote
  protocol. There are no `bare-helper`, `sudo-helper`, direct-sudo, or
  auto-detected deployment modes.
* The remote account can receive Btrfs streams but cannot get a shell, use port
  forwarding, run arbitrary commands, or delete completed backups.
* The first full transfer is explicit. A missing incremental parent never turns
  into an accidental full transfer.
* An interrupted transfer is recoverable without guessing whether a snapshot is
  complete. Retrying a completed transfer is safe and idempotent.
* Parent selection is based on Btrfs UUID relationships, never on a directory
  name alone.
* Installation and configuration have safe defaults, atomic writes, clear
  preflight checks, and useful errors. No `curl | sudo bash`, hand-edited
  `authorized_keys`, or hand-written sudoers line is required for the normal
  path.
* The security boundary is small enough to audit: one root local job and one
  narrowly scoped root receiver on the destination.

### Non-goals for the first reliable release

* No always-running local daemon.
* No D-Bus, polkit, KDE/Qt, tray applet, or Plasma widget in the backup path.
* No database needed to decide whether an incremental send is possible.
* No support for arbitrary remote shell commands or arbitrary remote paths.
* No attempt to encrypt Btrfs metadata at the application layer. SSH protects
  the transfer; LUKS or an encrypted destination filesystem protects data at
  rest.

The existing tray and GUI may be reintroduced later, but they must call the
same CLI/systemd interface and must not create a second backup implementation.

## 2. Why the current setup fails

The reported failure is a design failure, not a missing `chmod`:

```text
 destination helper mode: bare-helper
 btrfs receive exited 1: ERROR: cannot open /mnt/1tb_ssd: Operation not permitted
```

`btrfs receive` is a privileged Btrfs operation. Owning the leaf directory is
not sufficient when the receiving process is an ordinary SSH user; it also
needs access through every parent directory and the capability required by
Btrfs. The current setup can create a key that launches the helper as the
unprivileged backup user, while the client interprets a successful `true` probe
as proof that the helper is root-privileged. That probe proves only command
dispatch, not privilege.

The current design also has several ways for the two sides to disagree:

* the client guesses between a bare helper and `sudo -n helper`;
* the helper root is compiled into a script, rewritten with `sed`, or supplied
  through an environment assignment;
* `SSH_ORIGINAL_COMMAND` is a shell-like string that has to be parsed;
* the client sends raw paths and raw Btrfs verbs rather than a protocol request;
* setup can install an unlocked key, a forced key, or a forced key whose
  command does or does not contain `sudo`.

Adding another probe or another hint to that matrix will not make it reliable.
The replacement has exactly one deployment contract:

> The key is forced to run one fixed receiver through one fixed `sudoers` rule.
> The receiver reads a small, versioned request protocol from standard input.
> It uses a destination root from a root-owned file on the destination. The
> client never supplies a remote filesystem path or a remote command.

The destination directory remains inaccessible to the SSH account itself. The
receiver runs as root and performs the Btrfs operation. This is both more
secure and more likely to work than recursively opening permissions on a
mounted backup disk.

## 3. Product shape

The product has three pieces in the reliable core:

1. **Local CLI** — `btrfs-remote-backup`. It validates configuration, creates
   read-only snapshots, finds a UUID-compatible parent, runs `btrfs send`, and
   reports sender and receiver failures separately.
2. **Local systemd timer** — a persistent hourly timer starts a short-lived
   root service. There is no stale daemon state and no PID-file protocol.
3. **Remote receiver** — a root-owned, forced SSH helper with a fixed protocol.
   It owns all remote `btrfs receive`, finalization, inventory, and recovery
   operations.

```text
                 local machine                         backup machine

  systemd timer ──> btrfs-remote-backup (root)  SSH  forced receiver (root)
                         │                         │
       local read-only snapshot                    ├─ fixed destination root
                         │                         ├─ btrfs receive
                  btrfs send | SSH stream          ├─ verify received_uuid
                         │                         └─ structured response
                  local journal
```

The local process and remote receiver are version-negotiated. An incompatible
receiver fails during `check`, before a snapshot is made or a byte is sent.

## 4. Minimal user experience

### 4.1 Install the local package

The normal installation is one package operation:

```console
sudo apt install btrfs-remote-backup
```

For a source checkout the equivalent is:

```console
sudo ./install.sh
```

`install.sh` must not invoke `pip`, install GUI dependencies, enable an
unconfigured timer, or install D-Bus policies. It installs the CLI, its systemd
service and timer, and the example-free configuration directory. Runtime
requirements are the distribution's Python 3.11+ (stdlib only), `btrfs-progs`,
OpenSSH client, and systemd. `zstd` is optional and is not used by default.

The package creates, with root ownership and restrictive modes:

```text
/etc/btrfs-remote-backup/
/var/lib/btrfs-remote-backup/
/var/lib/btrfs-remote-backup/ssh/
```

It does **not** create a pretend working configuration. Until setup writes one,
the timer remains disabled.

### 4.2 Set up the destination and local config

The one normal setup command is:

```console
sudo btrfs-remote-backup setup \
    --admin admin@backup.example \
    --path /mnt/1tb_ssd/btrfs-remote-backup-my-laptop
```

An optional `--port` is accepted for an administrator connection on a
non-standard SSH port. The command performs the following work:

1. Checks that the local sources are Btrfs subvolumes. It proposes `/` and
   `/home` when they are independent Btrfs subvolumes and clearly lists what
   will be protected. A user can pass repeated `--source` options to override
   the proposal.
2. Creates one Ed25519 key at
   `/var/lib/btrfs-remote-backup/ssh/id_ed25519`, mode `0600`, owned by root.
   It never puts the backup key in a user's home directory or in the TOML
   file.
3. Verifies the administrator host key using a root-owned known-hosts file.
   It never uses `StrictHostKeyChecking=no` or silently accepts a changed host
   key.
4. Uses the administrator SSH connection to install the remote receiver and
   pass the public key over standard input. The remote installer is the exact
   version shipped with the local package; it is not downloaded from an
   unpinned URL.
5. The remote installer validates the target filesystem, creates the dedicated
   `btrfs-backup` account, installs the root-owned receiver, installs its
   root-owned destination configuration, writes the restricted key, validates
   sudoers with `visudo`, and installs the remote retention timer. All writes
   are staged and renamed into place only after validation.
6. Writes `/etc/btrfs-remote-backup/config.toml` atomically, runs the complete
   protocol preflight, and only then enables the local timer.
7. Offers to start the first full backup. Saying yes is equivalent to the
   explicit command below; saying no leaves the timer waiting for it.

If the administrator connection cannot be automated, setup prints one exact
command for the administrator to run. It still transfers the public key through
standard input and installs all files as one transaction; the user does not
copy lines into `authorized_keys` or edit sudoers by hand. The normal README
path must not recommend a `curl | sudo bash` pipeline.

### 4.3 Start the first backup

A full send is always an explicit act:

```console
sudo btrfs-remote-backup backup --full
```

After that, the timer runs incrementals automatically. If no compatible parent
exists, a scheduled run exits with a distinct `NEEDS_FULL` status and a concise
message telling the user to run the command above. It does not send a full
snapshot merely because a directory name or a remote listing changed.

### 4.4 Manual operation and diagnostics

The core commands are intentionally few:

```console
sudo btrfs-remote-backup check       # local and remote preflight
sudo btrfs-remote-backup backup      # incremental, never implicit full
sudo btrfs-remote-backup backup --full
btrfs-remote-backup snapshots        # read-only inventory
btrfs-remote-backup restore ...      # later, through the same protocol
```

Logs go to stdout for manual runs and journald for systemd runs. The error
always identifies the stage (`snapshot`, `send`, `receive`, `finalize`, or
`retention`) and includes the relevant stderr without hiding the other end's
exit status.

## 5. Minimal configuration

Setup writes a short versioned file. A freshly configured machine normally has
only this information:

```toml
version = 2
sources = ["/", "/home"]

[destination]
host = "backup.example"
port = 22                         # omitted by setup when it is 22
path = "/mnt/1tb_ssd/btrfs-remote-backup-my-laptop"
```

The setup account is not a runtime setting. The runtime SSH account is always
`btrfs-backup`, the helper path is fixed by the remote installer, and the key
path is fixed by the local package. Removing those fields eliminates the most
common ways to configure a connection that can probe but cannot receive.

Optional settings have conservative defaults and are added only when changed:

```toml
[schedule]
interval = "1h"

[retention]
keep_all_hours = 24
keep_daily = 14
keep_weekly = 8
keep_monthly = 12
keep_yearly = 3

[transfer]
compression = "none"              # none | zstd; negotiated during check
```

The configuration has no `helper`, `user`, `key`, `sudo`, `allow_full_send`, or
remote-shell fields. A destination path is a local description of the remote
root; the receiver uses its own root-owned copy and never trusts a path from a
request. One configured destination path is one backup namespace. Multiple
clients must use separate paths.

### Local staging locations

A single global snapshot directory is unsafe because `/` and `/home` may be on
different Btrfs filesystems. During setup, the program finds a staging
location on the same Btrfs filesystem as each source, creates it if necessary,
and verifies it by creating and deleting a probe snapshot. The chosen locations
are stored in a root-owned internal file, not exposed as normal user options.

A source is never silently treated as a complete machine image: every mounted
nested Btrfs subvolume that should be protected must appear in `sources`.

## 6. Canonical remote installation

The remote setup is intentionally boring and idempotent. It requires a Linux
host with `btrfs-progs`, OpenSSH server, `sudo`, and systemd. The target path
must already be on a mounted Btrfs filesystem or be creatable on one.

It creates:

```text
btrfs-backup user                 locked password, no interactive use
/usr/local/libexec/
  btrfs-remote-backup-receiver    root:root, mode 0755
/etc/btrfs-remote-backup/
  receiver.conf                   root:root, mode 0644, fixed root path
/etc/sudoers.d/
  btrfs-remote-backup              exact receiver command only
~btrfs-backup/.ssh/authorized_keys root:root, mode 0600
```

The destination root and all of its parent traversal are used only by the root
receiver. The `btrfs-backup` user does not own the backup data. The installer
must refuse to reuse a non-empty path unless it is explicitly told to adopt an
existing namespace; it must never recursively `chown` a user's backup disk.

The single authorized-key entry has the equivalent of:

```text
command="/usr/bin/sudo -n /usr/local/libexec/btrfs-remote-backup-receiver --stdio",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty,no-user-rc ssh-ed25519 AAAA... btrfs-remote-backup
```

The actual line is generated with the installed absolute paths. The sudoers
entry permits exactly the receiver with exactly `--stdio`, with no arbitrary
arguments and no environment modification. The receiver rejects a non-empty
`SSH_ORIGINAL_COMMAND`; the SSH client never sends a remote shell command.

There is therefore one privilege path, and it is testable end to end:

```text
SSH key -> forced command -> sudo -n fixed receiver --stdio -> root -> btrfs
```

There is no `BACKUP_ROOT` environment override, no path rewriting with `sed`,
no `sudo btrfs ...` command generated by the client, and no mode probe whose
success could be mistaken for root privilege.

## 7. Remote protocol

The receiver is a protocol endpoint, not a general-purpose command helper. The
connection is opened with a fixed SSH invocation and data is sent on standard
input. The request header is a short, length-limited, tab-separated protocol
line; all fields are restricted to a documented character set. The header is
followed by EOF for read-only operations or by the Btrfs stream for `RECEIVE`.

Illustrative requests (these are protocol frames, not shell commands):

```text
BRB/1\tHELLO\n
BRB/1\tINVENTORY\troot\n
BRB/1\tRECEIVE\troot\t2026-10-03T222223Z-a1b2c3d4\t<source-uuid>\tnone\n
<raw btrfs send stream>
```

The receiver implements only:

* `HELLO` — protocol version, receiver version, destination filesystem UUID,
  free-space summary, and capability flags;
* `INVENTORY` — complete snapshots for one validated source ID, including
  UUID, `received_uuid`, ID, and completion status;
* `RECEIVE` — receive one stream into an isolated incoming subvolume, verify
  it, finalize it, and return a structured result;
* `EXPORT` — a future read-only restore stream, never a write or delete
  operation.

There is no `mkdir`, `ls`, `rm`, arbitrary `btrfs`, environment assignment, or
path argument in the protocol. Source IDs and snapshot IDs are generated by
the client and checked again by the receiver against strict regular
expressions. The receiver constructs every path below its configured root and
uses `--` for every filesystem command.

Compression is negotiated by `HELLO`. `none` is the default because it has the
fewest dependencies and failure modes. If both sides advertise zstd and the
configuration explicitly selects it, the receiver runs a fixed
`zstd -d -c` stage internally; a client never sends a shell pipeline to the
remote host.

## 8. Backup transaction and correctness rules

Each source is processed independently, but one run holds a single `flock`
from `/run/lock/btrfs-remote-backup.lock`. There are no PID files and no
"stale lock age" heuristic.

### Preflight

Before making a snapshot, the client verifies:

* source is the expected Btrfs subvolume and its staging directory is on the
  same filesystem;
* destination host key, SSH authentication, receiver protocol version, fixed
  destination root, Btrfs filesystem, and free space are valid;
* no same-source transaction is already pending;
* local and remote tools required by the selected compression mode exist.

A failed preflight leaves both filesystems untouched.

### Parent selection

1. Create a new read-only local snapshot and record its UUID from
   `btrfs subvolume show`.
2. Ask the receiver for the remote inventory, including each snapshot's
   `received_uuid`.
3. Inspect local staging snapshots and match a local snapshot UUID to a remote
   `received_uuid`. The newest matching pair is the only valid parent.
4. If the caller supplied `--full`, send without `-p`. Otherwise, if there is
   no exact match, stop with `NEEDS_FULL`.

Snapshot names are display labels and transaction IDs. They are never used as
proof that two subvolumes are related. A remote snapshot whose `received_uuid`
is missing or does not match a local UUID is not an incremental parent.

### Receive and commit

For a receive request, the receiver:

1. validates the source ID, snapshot ID, expected source UUID, and compression;
2. creates `<root>/<source>/incoming/<snapshot-id>` as a transaction target;
3. runs `btrfs receive` as root, checking the receive exit status separately
   from the sender's exit status;
4. verifies that the received subvolume and its `received_uuid` are present and
   equal to the source snapshot UUID;
5. creates the final read-only snapshot at
   `<root>/<source>/<snapshot-id>` using the Btrfs operation that preserves
   `received_uuid`, then removes only the matching incoming subvolume;
6. verifies the final post-condition and emits an `OK RECEIVED` response.

The final name is never visible in inventory before the receiver has verified
it. An incoming subvolume is not a backup and is never selected as a parent.
The receiver does not use `mv` or a generic recursive delete as a substitute
for the Btrfs finalization operation.

If the final snapshot already exists with the expected `received_uuid`, the
receiver returns `ALREADY_COMPLETE` without receiving the stream again. If the
same ID exists with another UUID, it refuses the request. This makes a lost SSH
response safe to retry.

The local snapshot is not deleted until the remote final post-condition has
passed. Local cleanup then keeps enough recent snapshots to provide a parent
for the next run; it never deletes the only local copy before the remote
inventory confirms success.

### Interruption and recovery

* A killed sender causes the receiver to abort and leave no completed snapshot.
* A killed receiver may leave an `incoming` subvolume. The next preflight
  invokes a fixed recovery operation that removes only stale incoming
  transactions after checking their validated ID and age.
* A network disconnect after a successful receive is resolved by inventory and
  UUID comparison, not by blindly sending the snapshot again.
* A corrupt, unexpected, or ambiguous remote entry is quarantined and reported;
  it is never guessed at or deleted automatically.

## 9. Retention and restore

### Retention

Retention is a remote concern and is not exposed as a destructive SSH
operation. The remote installer installs a local systemd timer that runs the
receiver's root-only prune code on the destination host. The backup key can
create and inspect snapshots, but cannot delete completed snapshots. This
prevents a compromised source machine or stolen backup key from erasing the
backup history through the network protocol.

The prune job:

* considers only verified final snapshots with valid UTC IDs;
* never considers `incoming`, malformed names, the newest snapshot, or a
  snapshot younger than the safety horizon;
* keeps all snapshots in the recent window and the newest snapshot in each
  daily, weekly, monthly, and yearly bucket according to the configured
  policy;
* deletes only the exact Btrfs subvolume selected by the pure retention
  function, and records every deletion in the remote journal.

If the remote host has no systemd, retention is disabled with a clear warning;
backups are not made less safe to make pruning work.

### Restore

Restore is built after the receive path is stable and uses the same forced
receiver. It has two safe forms:

* `EXPORT` streams selected files from a verified read-only snapshot for a
  restore into a new directory; paths are relative, validated, and never
  passed through a remote shell.
* A whole-subvolume restore streams a Btrfs send from a verified snapshot into a
  new local subvolume. It never overwrites the live subvolume implicitly.

A future GUI may present these operations, but the CLI remains the reference
implementation.

## 10. Local scheduling and service hardening

The local package installs only:

* `btrfs-remote-backup.service`, a root `Type=oneshot` job;
* `btrfs-remote-backup.timer`, hourly and `Persistent=true`;
* the CLI and its configuration/state directories.

The timer is enabled by `setup`, not by package installation. A scheduled run
that needs a full backup is reported as a condition requiring user action, not
as a loop of implicit full sends.

The service uses `flock`, private temporary files, `NoNewPrivileges=yes`, a
restricted address-family set, and a capability bounding set limited to what
Btrfs snapshot/send and reading the selected sources require. Writable paths
are explicitly listed for configuration, staging, lock, and logs. Sandboxing
options are tested against `/`, `/home`, separate Btrfs filesystems, and nested
subvolumes before being enabled; a hardening option that prevents a valid
snapshot is not considered hardening.

The job has no listening socket and no user-controlled IPC endpoint. A user
must have the normal local administrative authority to start a backup or
restore. A GUI, if added later, can request the systemd unit through a narrowly
scoped polkit rule without putting D-Bus in the core design.

## 11. Security model

### Local machine

* The backup job runs as root because Btrfs snapshot/send and reading all
  selected files require it. The package and configuration are root-owned.
* The SSH private key is root-readable only. It is dedicated to this one
  destination and can be revoked by removing one authorized-key entry.
* The known-hosts file is root-owned. Changed host keys stop the backup rather
  than being accepted.
* Every local subprocess is an argument vector. No local path is passed to
  `eval`, `sh -c`, or an interpolated remote shell command.

### Destination machine

* The SSH account is dedicated to this client and has a locked password.
* The key has forced command, no TTY, no forwarding, no agent forwarding, no
  X11 forwarding, and no user startup file.
* The account cannot access the destination data directly. Only the fixed,
  root-owned receiver can do so.
* Sudo permits one absolute receiver executable with one fixed mode. The
  receiver has a finite protocol, strict input limits, fixed root configuration,
  and no arbitrary command or path operation.
* Completed snapshot deletion is local to the destination's retention service,
  not available to the backup key.
* The receiver and its parent directories are root-owned and are checked for
  unexpected writability during `check`.

SSH protects data in transit. If the destination disk may be stolen, the
operator must use LUKS or another filesystem/block-device encryption layer.
Btrfs send is not an application-level encryption format.

## 12. Files and implementation shape

The replacement should converge on a small tree rather than adding more
front-ends to the existing one:

```text
src/btrfs_remote_backup/
  cli.py              # check, setup, backup, snapshots, restore
  config.py           # v2 schema and atomic writer
  btrfs.py            # argv-only Btrfs operations and parsers
  protocol.py         # framed SSH receiver protocol
  backup.py           # transaction, UUID parent matching, rollback
  retention.py        # pure retention policy
  runner.py           # subprocess and separate exit statuses
remote/
  btrfs-remote-backup-receiver
  setup-remote.sh
  prune-remote.sh
data/systemd/
  btrfs-remote-backup.service
  btrfs-remote-backup.timer
  btrfs-remote-backup-prune.service
  btrfs-remote-backup-prune.timer
```

The existing `daemon/`, D-Bus policy, polkit actions, GUI dependency, helper
mode detection, `helper` config field, and remote raw-command verbs are retired
from the core implementation. They should not be carried forward under new
names.

There is no SQLite inventory in v1. Btrfs UUIDs and the receiver's verified
inventory are the source of truth; systemd's journal is the run history. A
small root-owned status file may cache UI summaries, but the backup decision
must be reproducible from Btrfs metadata after deleting it.

## 13. Migration from the current implementation

This is a protocol and configuration version change, not a silent in-place
switch:

1. The new client refuses the old ambiguous configuration with a migration
   message rather than guessing which helper mode was intended.
2. Re-running `setup` creates a new dedicated key and installs the canonical
   receiver. It does not delete old remote snapshots or old local snapshots.
3. Existing remote snapshots can be adopted read-only only after their
   `received_uuid` values are inventoried. A later `migrate --adopt` command may
   record matching local parents; it must never infer identity from names.
4. Old `transfer` leftovers are shown by `check` and removed only when they are
   validated as stale incoming subvolumes. No `rm -rf` cleanup is run against
   an unverified path.
5. The old helper and old sudoers entry are removed only after a successful
   canonical preflight. A failed migration leaves the old data intact.

## 14. Acceptance tests before implementation is called complete

The implementation is not complete when a mocked `true` command succeeds. It
must pass these tests with two real loopback Btrfs filesystems and a real
restricted `sshd` account:

1. Fresh setup creates the account, key restriction, sudoers rule, fixed root,
   and timers idempotently. A second setup makes no destructive changes.
2. `check` proves the receive process is root-privileged and can access the
   configured mount, not merely that a helper answers `true`.
3. First `backup` refuses without `--full`; `backup --full` succeeds.
4. The next backup is incremental and its parent is selected by UUID.
5. Renaming a remote directory, deleting a local label, or recreating a
   same-named snapshot cannot make an invalid parent look valid.
6. A receive failure reports receiver status; a sender failure reports sender
   status; neither is hidden by a pipeline exit code.
7. Kill the sender, receiver, and SSH connection at each transaction stage.
   Rerun and verify no corrupt final snapshot and no duplicate final snapshot.
8. Send source names, IDs, and protocol fields containing shell metacharacters
   and invalid bytes. They are rejected without command execution or traversal
   outside the fixed root.
9. The backup key cannot obtain a shell, run `btrfs`, forward a port, alter the
   receiver configuration, or delete a completed snapshot.
10. Remote retention keeps the specified buckets and never deletes the newest
    or an incoming/unknown subvolume.
11. Setup and backup work with a non-default SSH port, a parent mount with
    restrictive permissions, `/home` on a different Btrfs filesystem, and a
    destination path containing spaces.
12. A version mismatch fails before creating a local snapshot and instructs the
    user to rerun setup.

Only after these tests pass should a tray or Plasma integration be considered.
The UI should improve discoverability, not add another way for the backup to
be configured incorrectly.
