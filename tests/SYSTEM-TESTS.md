# System tests — design

How to test `btrfs-remote-backup` against **real** Btrfs filesystems, **real**
SSH, a **real** systemd/D-Bus/polkit stack and, where possible, a **real** KDE
Plasma session — locally and on GitHub Actions — **without touching the machine
that runs the tests**.

Status: **implemented** (S1–S5), run with `tests/systemtests/run-vm.sh`. This
document keeps the reasoning; where the implementation deviates from the
original plan, the text says so (§4 image, §11 open gaps).

---

## 1. The isolation rule

Like `tests/unit-tests/`, the system tests must **never modify the hosting
environment**: no `sudo`, no loop devices, no mounts, no kernel modules, no
packages, no files outside the build directory, no host services, no host D-Bus
session, and no change to `~/.ssh`.

The system tests nevertheless need root, loop devices, `mount`, a running
`sshd`, a dedicated `btrfs-backup` account, `/etc/btrfs-remote-backup/…`,
installed systemd units and polkit actions — everything the product does to a
real machine. The only way to have both is to **give them a machine of their
own**:

> Every system test runs inside a **disposable virtual machine**. The VM is the
> "host" that `install.sh`, `setup-remote.sh`, the daemon and the tests are
> allowed to modify. It is booted from a read-only image with a throwaway
> overlay and discarded afterwards.

What the real host does, and nothing more:

| Host action | Why it is harmless |
|---|---|
| build the VM image (unprivileged, into `build/systemtest/`) | writes only below the build directory |
| boot it with QEMU/KVM as the invoking user | needs only access to `/dev/kvm`; no root |
| share the checkout **read-only** and one results directory **read-write** | the VM cannot change the source tree |
| read JUnit XML, logs and screenshots from the results directory | — |

`run-vm.sh` keeps the base image, the prepared test image, the throwaway
overlay of each run and the results in `build/systemtest/`, so nothing lands in
`~/.cache` or elsewhere.

**Provisioning is separate from running.** Installing QEMU and the image tools
(`qemu-utils`, `dosfstools`, `mtools`, `curl`) and granting the user access to
`/dev/kvm` are one-time prerequisites done by the operator — or by the
ephemeral CI runner's setup steps — just as `pip install -e '.[dev]'` is for
the unit tests. The test run itself (`run-vm.sh` plus the suite) installs and
modifies nothing on the host; it checks the prerequisites and stops with a
hint if one is missing.

Inside the VM, the loopback Btrfs filesystems of §4 give each test its own
throwaway source and destination filesystems, so tests also do not modify the
VM's root filesystem more than the product itself would.

### Why not loopback Btrfs directly on the host?

Loop devices and mounts are kernel-global and need root. A test that crashes
between `losetup` and teardown leaves a busy loop device and a mount on the
developer's machine; `losetup -D` (detach *all*) or a stray `umount` can hit
devices that are not ours; `modprobe btrfs` loads a module. A private mount
namespace hides the mount but not the loop device, and Btrfs cannot be mounted
from an unprivileged user namespace. Loopback Btrfs stays the right
*filesystem* fixture — but only inside the VM.

### The guard

`tests/systemtests/conftest.py` refuses to run anywhere else. At collection time
it checks all of:

- `/etc/btrfs-remote-backup-systemtest` exists (written only into the test image),
- the kernel command line contains `brb.systemtest=1` (set only by the launcher),
- `systemd-detect-virt --vm` reports a VM,
- the effective UID is 0.

If any check fails it calls `pytest.exit(…, returncode=4)` with a hint to use
`tests/systemtests/run-vm.sh`. A refusal is a loud error, not a skip, so a
misconfigured CI job cannot pass green with zero tests. `sudo pytest
tests/systemtests` on a workstation therefore does nothing.

---

## 2. Scope versus the unit tests

| | `tests/unit-tests/` | `tests/systemtests/` |
|---|---|---|
| **Question answered** | "Is the logic right?" | "Does it actually work?" |
| **Subprocesses** | faked (`FakeRunner`) | real `btrfs`, `ssh`, `tar`, `rsync`, `systemctl` |
| **Filesystem** | `tmp_path`, ordinary dirs | real Btrfs on loopback images inside the VM |
| **Privileges** | none | root — inside the VM only |
| **Network** | none | real SSH within the VM |
| **Host modification** | none | none (§1) |
| **Runtime** | ~2 s | minutes |
| **Runs on** | every push, 3 Python versions | every push (own workflow), nightly, on demand |

The guiding rule: **a bug should be caught by the cheapest scope that can catch
it.** Retention arithmetic does not need a real filesystem; whether `btrfs send
-p` accepts our parent does. Where coverage must exist:

1. Every data-transforming function has unit tests.
2. Every destructive operation has a rollback test.
3. Every security boundary (remote receiver, restore paths, remote command
   construction, D-Bus authorization) has an attack test.
4. **Every assumption about the kernel, Btrfs, OpenSSH, systemd or polkit has a
   system test**, because a fake cannot tell us whether they agree with us.

Regressions get a test at the cheapest scope that would have caught them, in
the same change as the fix. A system test that only re-checks what a unit test
already proves is not worth its runtime.

---

## 3. Why these are needed

The unit suite fakes every subprocess, which leaves a class of bug structurally
invisible. These all pass unit tests and can still be wrong:

- **`btrfs send -p` rejects our parent.** We match local `UUID` to destination
  `received_uuid`; only the kernel can confirm that is sufficient.
- **`received_uuid` does not survive finalize.** The receive-into-`incoming/`,
  re-snapshot read-only, delete-incoming sequence exists because a rename loses
  it. If it ever stopped working, every *subsequent* backup would need a full
  send — while the current run still looks green.
- **An interrupted receive leaves something the next run trips over**, or a
  retry after a lost response creates a duplicate instead of `ALREADY_COMPLETE`.
- **The real deployment differs from the test seam.** `test_remote_helper.py`
  rewrites the receiver's `CONFIG_FILE` and drops the root-ownership check so
  it can run unprivileged; the shipped receiver, `setup-remote.sh`, the sudoers
  rule and the forced key have never run together.
- **The hardened daemon unit is too strict** (`ProtectSystem=strict`,
  `ReadWritePaths`/`ReadOnlyPaths`, `SystemCallFilter=@system-service`,
  the capability bounding set) and the daemon cannot actually snapshot.
- **polkit denies what we expect it to allow**, so the tray's buttons do nothing.
- **rsync or tar loses ownership, ACLs, xattrs or hardlinks** on restore —
  discovered only when someone restores.

---

## 4. The test VM

### Image

The image is declared in the repository (`tests/systemtests/vm/`): a pinned
Debian cloud image plus cloud-init plus qcow2 overlays. The design first named
[mkosi](https://github.com/systemd/mkosi); its unprivileged build needs user
namespaces, which Ubuntu 24.04 restricts by default
(`kernel.apparmor_restrict_unprivileged_userns=1`, also on GitHub's runners),
and lifting that would modify the host. The cloud image needs nothing but QEMU
and two FAT tools. The properties matter, not the tool:

- a pinned distribution release (`vm/image.conf`: a dated Debian 13 `generic`
  build, verified by its SHA512 sum; Fedora as a second target later) with
  systemd as PID 1, D-Bus, polkit, OpenSSH server, `btrfs-progs`, `zstd`, `pv`,
  `tar`, `rsync`, `acl`, `attr`, Python ≥ 3.11, `dbus-fast`, PyQt6, `qasync`,
  `pytest`, `pytest-asyncio`; for S5 additionally Xvfb, `plasma-workspace`,
  `kded6` and an icon theme;
- the guard marker `/etc/btrfs-remote-backup-systemtest`;
- an **ephemeral** boot: writes go to an overlay that is thrown away, so every
  run starts from the same clean state;
- the checkout shared **read-only** (9p; virtiofsd's sandbox would need the
  same user namespaces) and copied into the VM before installing, so
  `install.sh` never writes into the host's tree;
- one results directory shared read-write for JUnit XML, the pytest log,
  `journalctl` exports, the serial console and screenshots.

How the image is made (`run-vm.sh`):

1. **Download** the pinned base image once and check its SHA512 sum.
2. **Prepare** a qcow2 overlay on it, once per configuration: cloud-init (a
   NoCloud seed on a FAT image labelled `CIDATA`, made with `mkfs.vfat` and
   `mcopy`) runs `vm/prepare.sh`, which installs the packages, writes the
   guard marker, creates the test users and the test-runner unit, and copies
   the kernel, initrd and root command line out of the VM. The overlay is
   cached under a key of `vm/image.conf` and `vm/prepare.sh`.
3. **GUI layer** (only for S5): another overlay on the prepared image, where
   `vm/prepare-gui.sh` adds Plasma and Xvfb, keyed on that script as well.
4. **Run**: a throwaway overlay, booted with `-kernel`/`-initrd`, so the
   launcher sets the kernel command line (`brb.systemtest=1`, the tiers,
   extra pytest arguments) and the image's bootloader never carries the
   guard flag. A unit gated on `brb.systemtest=1` runs `vm/run-in-vm.sh`:
   copy the checkout, `install.sh`, pytest, journal export, power off.

There is no SSH into the VM: results come back through the share, and the
serial console streams to the launcher's terminal.

`install.sh` and `remote/setup-remote.sh` run **for real** inside the VM. That
is the point: the deployment path is exercised exactly as a user runs it.

### Topology

One VM plays both roles:

- **client** — the product installed with `install.sh`, the daemon running as a
  system service, a source Btrfs filesystem;
- **backup host** — `setup-remote.sh` creating the `btrfs-backup` account,
  receiver, root-owned `receiver.conf`, sudoers rule and forced key, with the
  destination root on a second Btrfs filesystem; reached over SSH on
  `localhost`.

Two Btrfs filesystems keep the essential property (send and receive on
different filesystems). A two-VM topology adds a real network and a distinct
host key; it is worth adding for the release-candidate run, not first.

### Loopback Btrfs fixtures (inside the VM)

Each test gets throwaway filesystems from sparse files under `tmp_path`:

```python
@pytest.fixture
def btrfs_fs(tmp_path_factory):
    """A freshly formatted, mounted Btrfs filesystem, destroyed afterwards."""
    base = tmp_path_factory.mktemp("btrfs")
    image, mountpoint = base / "fs.img", base / "mnt"
    mountpoint.mkdir()
    run(["truncate", "-s", "2G", image])            # sparse: costs only what is written
    run(["mkfs.btrfs", "-q", image])
    device = run(["losetup", "--find", "--show", image]).stdout.strip()
    try:
        run(["mount", device, mountpoint])
        try:
            yield mountpoint
        finally:
            if run(["umount", mountpoint], check=False).returncode != 0:
                run(["umount", "-l", mountpoint], check=False)
    finally:
        run(["losetup", "-d", device], check=False)  # only our device, never -D
```

- Use `tmp_path` on the VM's disk, not a tmpfs: sparse images in RAM exhaust
  the VM's memory.
- Record the loop device and detach **only that one**. `losetup -D` is never
  used, even in the VM, so one test cannot pull a device out from under another.
- Teardown lives in `finally`, not at the end of the test body. Try a normal
  `umount` first and fall back to `umount -l`, so a handle left open by a
  failing test does not cascade into the rest of the session.
- At session start, assert that `btrfs` appears in `/proc/filesystems` and that
  `btrfs-progs` supports what we rely on; fail loudly otherwise (no
  `modprobe`, no silent skip).
- The destination must be larger than the source, since it holds several
  snapshots. `mkfs.btrfs` needs ≥ ~110 MB; 2 GB is room for realistic
  histories.

Product paths are pointed into the fixtures through the config, never by
patching code: `[paths] snapshot_base`, `state` and `lock` live on or beside
the source filesystem, and `receiver.conf` names the destination filesystem.

---

## 5. Test tiers

Ordered by the infrastructure they need. Each tier runs in the same VM image;
the tiers only differ in which fixtures they start.

### S1 — Btrfs core (loop devices, local destination)

No network. Drives the real `job.py` through a **local destination**, so the
whole backup transaction runs against the kernel.

| Test | Asserts |
|---|---|
| `test_full_send_roundtrip` | file contents identical after send/receive |
| `test_local_destination_space_is_measured_and_cached` | after a run the manager reports and caches the destination's `btrfs filesystem usage` figures |
| `test_received_uuid_survives_finalize` | final snapshot's `received_uuid` == source snapshot `UUID` **after** finalize; no `incoming/` leftover |
| `test_incremental_send_accepted` | second run sends with `-p` and the kernel accepts it |
| `test_incremental_chain_of_five` | five successive runs stay incremental; no silent full send |
| `test_only_changed_data_transferred` | the incremental stream is much smaller than the full one |
| `test_parent_selected_by_uuid_not_name` | renaming a destination snapshot keeps it a parent |
| `test_same_name_with_other_uuid_is_not_a_parent` | a same-named local snapshot with a different UUID is not one |
| `test_parent_missing_needs_full` | with no common parent and `allow_full_send = "never"`/`"ask"` the run reports `NEEDS_FULL` before any stream starts |
| `test_explicit_full_send_succeeds_when_refused_otherwise` | `--full` overrides `never` |
| `test_killed_send_rolls_back` | SIGKILL of `btrfs send` mid-stream: no final snapshot, local snapshot rolled back, failure recorded as the **send** stage |
| `test_killed_receive_rolls_back` | the same for `btrfs receive`, recorded as the **receive** stage |
| `test_retry_after_killed_send_is_clean` | the next run starts from a clean slate |
| `test_retention_deletes_real_subvolumes` | pruned snapshots are gone from `btrfs subvolume list` after `btrfs subvolume sync`; the newest snapshot and the current parent survive |
| `test_retention_never_deletes_the_next_parent` | a policy that keeps nothing still keeps the snapshot just sent; the next run is incremental |
| `test_snapshots_are_readonly` | writes into a local or destination snapshot fail |
| `test_nested_subvolumes` | a nested subvolume is an empty directory in the local snapshot and absent from the backup (README says so) |

`test_received_uuid_survives_finalize` is the single most valuable test in the
project: it guards the one workaround whose failure is silent. Free space is
not asserted directly: Btrfs releases deleted subvolumes asynchronously, which
makes `filesystem usage` flaky.

### S2 — Remote receiver and transport (+ sshd, real deployment)

The product's guided remote setup (`run_remote_setup`, as used by the CLI and
the wizard) provisions the receiver through an administrator SSH account: it
uploads and runs `setup-remote.sh` with `sudo`, pins the host key and checks
the result. Backups then go over SSH to `localhost` with the root-owned key
and known-hosts that setup created (in-process job manager here; through the
hardened daemon in S3). Each test backs up its own source name. Attack tests
on the forced key compare against the unrestricted administrator key as a
positive control.

| Test | Asserts |
|---|---|
| `test_setup_remote_creates_deployment` | account, forced key, sudoers rule, root-owned `receiver.conf`, receiver and prune timer exist with the documented owners and modes (`authorized_keys` 0640 in a 0750 dir) |
| `test_backup_over_ssh` | full, then incremental round-trip through the real forced key → `sudo -n … --stdio` → receiver |
| `test_received_uuid_survives_remote_finalize` | as in S1, but finalized by the receiver |
| `test_backup_account_cannot_run_anything_else_with_sudo` | the sudoers rule allows exactly `<receiver> --stdio` |
| `test_local_prune_timer_service_runs` | the backup host's prune service succeeds |
| `test_forced_key_has_no_shell` | `ssh … /bin/sh`, `id`, `sudo`, `btrfs` with the backup key reach only the receiver, which refuses |
| `test_original_command_rejected_before_reading_the_protocol` | any non-empty `SSH_ORIGINAL_COMMAND` is refused before reading the protocol |
| `test_no_tty`, `test_no_port_forwarding`, `test_no_agent_forwarding` | `-tt`, `-L`, `-R` and `-A` give nothing (each with a positive control) |
| `test_invalid_tokens_rejected` | `..`, `/`, `;`, `$(…)`, whitespace, unknown operations and over-long frames are refused with an ERROR frame; no canary file, no new directory |
| `test_receiver_refuses_unsafe_config` | a `receiver.conf` that is not root-owned or is group/other-writable stops the receiver |
| `test_receiver_root_comes_only_from_its_config` | environment sent with `SetEnv` cannot move the root |
| `test_prune_accepts_no_path` | `PRUNE` only applies the stored policy within the source namespace; it cannot delete an arbitrary snapshot |
| `test_send_serves_only_final_snapshots` | `SEND` cannot read `incoming/`, a missing snapshot or a file |
| `test_first_backup_refuses_without_full_send_consent` | `ask` refuses, `--full` sends |
| `test_remote_retention_keeps_the_newest_snapshot`, `test_remote_retention_follows_the_policy` | the receiver's own prune applies the policy and never deletes the newest snapshot |
| `test_retry_after_lost_response` | dropping the connection after a successful receive, then retrying, yields `ALREADY_COMPLETE` and no duplicate |
| `test_connection_drop_mid_transfer` | killing the SSH session mid-stream fails cleanly; the next run's `RECOVER` removes the stale `incoming/` transaction |
| `test_compressed_transfer` | `compression = "zstd"` and `"auto"` produce identical data through a zstd stage |
| `test_auto_compression_falls_back_visibly_without_receiver_zstd` | with `zstd` missing on the receiver only, `HELLO` stops advertising it and `auto` falls back with a note |
| `test_hello_reports_the_backup_filesystem_space` | through the forced key, `HELLO` is followed by a `SPACE` frame with plausible `btrfs filesystem usage` figures of the real Btrfs root |
| `test_helper_version_mismatch` | a receiver below `MINIMUM_HELPER_VERSION` makes the client refuse to back up, with a clear message |
| `test_changed_host_key_stops_backup` | regenerating the VM's sshd host key fails the preflight before any snapshot is taken |
| `test_bandwidth_limit_and_port` | a non-default SSH port and a bandwidth limit both work end-to-end |

### S3 — Service (+ systemd, D-Bus, polkit)

Runs against the units, D-Bus policy and polkit actions that `install.sh`
installed in the VM. Unprivileged callers are users created in the image. The
"active session" user must have a real **local seat session** (getty autologin
on a VT in the image) and make its calls from inside that session: polkit
treats SSH and `su` sessions as inactive, so `allow_active` would not apply,
and a test-only polkit rule would defeat the test.

| Test | Asserts |
|---|---|
| `test_units_verify` | `systemd-analyze verify` accepts every shipped unit |
| `test_install_sh_installed_everything` | units, D-Bus and polkit policy, desktop files, translations, remote assets; `ExecStart` exists |
| `test_daemon_starts_under_hardening` | the hardened daemon unit can snapshot, send and prune with its `ReadWritePaths`, capabilities and `SystemCallFilter` |
| `test_daemon_backs_up_over_ssh_under_hardening` | the same over SSH to the S2 deployment |
| (both, additionally) | `GetStatus` reports the destination space afterwards: `btrfs filesystem usage` works in the sandbox, and the receiver's SPACE frames reach the cache |
| `test_config_changes_work_under_hardening` | `SetRetention` and `SetSchedule` write the config and the timer drop-in |
| `test_unconfigured_daemon_takes_no_snapshot` | with the example config `install.sh` ships, the daemon stays idle and reports the unreachable destination |
| `test_unconfigured_daemon_reports_setup_required` | with no config the daemon stays on the bus and reports "setup required" |
| `test_dbus_methods_reachable_for_unprivileged_users` | `GetStatus`/`ListRuns` from a user without a session |
| `test_timer_triggers_backup` | a drop-in `OnCalendar=*:*:0/10` makes the timer → `--trigger` → daemon create a snapshot |
| `test_persistent_catchup` | a missed timer window is caught up after restart; `Persistent=true` comes from the shipped unit |
| `test_trigger_and_manual_share_lock` | a timer run and a D-Bus `StartBackup` during a manual run result in one job, not two |
| `test_scheduled_run_honors_pause` | a paused daemon ignores the timer |
| `test_alice_has_an_active_local_session` | positive control: `pkcheck` from alice's tty1 session |
| `test_polkit_allows_backup_for_active_session` | `StartBackup` succeeds for the active-session user |
| `test_polkit_denies_backup_without_active_session` | a user without a local session cannot start, cancel or pause |
| `test_polkit_denies_configuration_and_restore` | a non-admin caller cannot `SetSchedule`, `SetRetention`, `RestorePaths`, `RestoreSubvolume` or `BrowseSnapshot` |
| `test_cancel_during_transfer` | `CancelBackup` stops a real transfer and rolls back |
| `test_bus_loss_restarts_daemon` | killing the daemon's bus connection makes it exit non-zero and systemd restart it |
| `test_journal_identifiers` | daemon, trigger and CLI log under their documented `SYSLOG_IDENTIFIER`s; user actions carry the audit `MESSAGE_ID` |

### S4 — Restore (+ rsync, GNU tar)

| Test | Asserts |
|---|---|
| `test_browse_local_snapshot` | a local destination's snapshot lists the real tree |
| `test_browse_remote_snapshot`, `test_restore_remote_file` | an SSH destination's snapshot is listed (`LIST`) and a single file fetched (`ARCHIVE`) through the receiver; nothing is mounted |
| `test_restore_remote_preserves_metadata` | the same metadata as `test_restore_preserves_metadata`, and holes, survive the tar stream from the receiver |
| `test_remote_file_access_cannot_leave_the_snapshot` | a symlink out of the backed-up tree, or `..`, cannot make the real receiver list or send the backup host's files; the link itself restores as a link |
| `test_restore_preserves_metadata` | ownership, mode, setuid, ACLs (also default ACLs), xattrs, hardlinks and absolute symlinks survive a file restore |
| `test_restore_sparse_file` | sparseness is preserved, by send/receive and by the file restore |
| `test_restore_does_not_overwrite_without_consent` | the default target is a new `Restored …` directory; the live file is untouched; an existing file is kept without `overwrite` |
| `test_restore_subvolume_roundtrip`, `test_restore_subvolume_over_ssh` | reverse send produces a subvolume identical to the snapshot, beside the local snapshot of the same name |
| `test_bootstrap_into_fresh_filesystem`, `test_bootstrap_cli_over_ssh` | bare-metal bootstrap onto an empty loopback Btrfs reconstructs the tree; a writable copy can be made |
| `test_backup_after_bootstrap_is_incremental`, `test_backup_after_bootstrap_over_ssh_is_incremental` | a bootstrapped snapshot placed in the snapshot directory is the parent of the next backup: `allow_full_send = "never"` succeeds, and the stream it sends is received |
| `test_traversal_blocked_for_real` | `../../etc/passwd`-style paths and a symlink out of the snapshot cannot be read or written |
| `test_restore_cli` | `btrfs-remote-backup restore` |
| `test_restore_through_the_daemon_into_a_home_directory` | `RestorePaths` into a folder below `/home`, as the restore browser does (`ProtectHome=no` and `ReadWritePaths=-/home` under `ProtectSystem=strict`) |

### S5 — GUI (+ Xvfb, Plasma)

GUI tests run **inside the VM**, on an Xvfb display and a private session bus.
They never touch the developer's display, session bus or Plasma shell. Every
GUI process runs as alice inside her active seat session (S3), so the tray's
calls reach polkit like a real desktop's; probes of the session bus run as
alice too.

1. **Offscreen Qt** (`QT_QPA_PLATFORM=offscreen`, `test_offscreen.py`): the
   tray applet opens the status, history, restore and settings windows
   against the real daemon, and its Back Up Now action starts a run.
2. **Xvfb + `kded6` + `plasmashell`** (`test_tray.py`, the `--gui` image
   layer): a real `org.kde.StatusNotifierWatcher` makes tray testing
   meaningful. The session sets what Plasma sets (`XDG_CURRENT_DESKTOP=KDE`,
   `KDE_SESSION_VERSION=6`; without the latter Qt's built-in KDE theme is
   off, the icon theme is `hicolor` and the tray has no icon at all). kded6
   loads the watcher module only on demand, so the fixture loads it, as a
   Plasma session start would; kded6 and plasmashell run with Qt's generic
   platform theme, the tray (under test) with the KDE one.

| Test | How |
|---|---|
| tray item registers | `RegisteredStatusNotifierItems` on the watcher contains our item |
| icon reflects state | read the item's `IconName`/`Status` properties over D-Bus, drive the daemon, assert they change |
| menu actions work | send `com.canonical.dbusmenu` `Event` to the item's menu; assert the daemon received `StartBackup` |
| notifications appear | monitor `org.freedesktop.Notifications` on the session bus and assert on the payload (Back Up Now while the daemon is down) |
| Dolphin service menu | invoking the service-menu command opens the restore browser for the given path |

**Assert over D-Bus, not over pixels**: icon name, status and menu structure
are D-Bus properties, so tests avoid theme, font and scaling flakiness.
Screenshots of the Xvfb display go to the results directory as failure
artifacts for humans. Wait for the `StatusNotifierWatcher` name on the bus
instead of sleeping.

Because `gui/presenter.py` and `gui/wizard_presenter.py` are Qt-free, the
*decisions* (which icon, tooltip, menu items, validation) are already unit
tested; S5 only proves the **plumbing** — that the decision reaches the screen
and the click reaches the daemon. That keeps it small. Visual appearance stays
a manual check before releases.

---

## 6. Acceptance criteria

The product is release-ready when these pass in the VM. Each maps onto the
tiers above.

| # | Criterion | Tier |
|---|---|---|
| 1 | Fresh `install.sh` installs daemon, timer, D-Bus, polkit, tray/GUI assets and translations in one step | S3 |
| 2 | A scheduled backup runs with no user logged in; a logged-in tray observes the same run and cannot start a duplicate | S3, S5 |
| 3 | AC, network, metered, schedule, pause and manual-override behaviour is visible and enforced | S3 |
| 4 | `setup-remote.sh` creates account, forced key, sudoers rule, fixed root, receiver and prune timer; a real receive privilege check succeeds | S2 |
| 5 | Setup persists the initial retention policy before the first full backup; presets and custom values produce the expected plan | S1, S3 |
| 6 | The first backup refuses without full-send consent; an explicit full backup succeeds and applies the policy | S1, S2 |
| 7 | The next backup is incremental and its parent is selected by UUID | S1, S2 |
| 8 | Send, receive, finalize and retention failures are separate stages in CLI, GUI, tray, journal and history | S1, S2, S3 |
| 9 | Killing sender, receiver or SSH at every transaction stage, then retrying, produces no corrupt or duplicate snapshot | S1, S2 |
| 10 | Invalid protocol fields cannot escape the fixed root or run a command; the backup key cannot get a shell, forward, or delete an arbitrary snapshot | S2 |
| 11 | Local and SSH destinations, zstd negotiation, bandwidth limit, non-default port, separate filesystems, restore, bootstrap and Dolphin all work through the daemon API | S1, S2, S4, S5 |
| 12 | A changed host key, helper-version mismatch, invalid retention policy or unmet network/power condition fails clearly before destructive work | S2, S3 |

---

## 7. Running

### Locally

```bash
tests/systemtests/run-vm.sh              # build/refresh the image, boot it, run S1–S4
tests/systemtests/run-vm.sh s1 s2        # selected tiers
tests/systemtests/run-vm.sh -k uuid s1   # extra pytest selection (-k, -x, --lf, -vv, --tb=…)
tests/systemtests/run-vm.sh --gui        # include S5 (adds the GUI layer to the image)
tests/systemtests/run-vm.sh --shell      # boot the VM interactively (root on the serial console)
tests/systemtests/run-vm.sh --tcg        # no KVM: emulate (very slow), explicit opt-in only
```

`run-vm.sh` runs as the invoking user and never calls `sudo`. It checks that
QEMU, the image tools and `/dev/kvm` are usable and stops with a hint
otherwise. The first run downloads the base image (~420 MB) and prepares the
test image (a few minutes, mostly package downloads); later runs reuse both
and take about four minutes for S1–S4. `BRB_VM_MEMORY`, `BRB_VM_CPUS`,
`BRB_VM_TIMEOUT` and `BRB_VM_DISK` override the VM's size and the time limit;
`BRB_VM_DEBIAN_MIRROR=http://ftp.de.debian.org` (for example) picks the Debian
mirror the image is prepared from, which does not change the cached image.

Everything lives in `build/systemtest/` (git-ignored): `cache/` holds the base
image and the prepared images, `results/` the outcome of the last run
(`junit.xml`, `pytest.log`, `install.log`, `journal.txt`, `journal.export`,
`console.log`, S5 failure screenshots). The launcher exits with pytest's exit
code.

Inside the VM, pytest runs as `python3 -m pytest -m systemtest
--basetemp=/var/tmp/brb-systemtest --junit-xml=… <tier directories>`: Debian 13
mounts `/tmp` as a tmpfs, and loopback images there would live in RAM. The
guard of §1 makes the VM the only place the tests can run. Fixture
filesystems are mounted below `/mnt/brb-systemtest/`, which the hardened daemon
can write (`ReadWritePaths=/mnt`) and see (pytest's temporary directories are
hidden from it by `PrivateTmp`).

Running `pytest` at the repository root never collects system tests:
`testpaths` is `tests/unit-tests`, and every system test also carries
`@pytest.mark.systemtest` (an unmarked one is a collection error, since
`-m systemtest` would silently deselect it).

### GitHub Actions

`.github/workflows/system-tests.yml` runs the same launcher with all tiers
(S1–S5, including the Plasma layer) on every push to any branch, nightly, and
on demand (`workflow_dispatch` with a `tiers` input). A newer push cancels the
running push build of the same branch. Standard `ubuntu-latest`
runners are VMs that expose `/dev/kvm`; the workflow grants the runner user
access with a udev rule, installs `qemu-system-x86 qemu-utils dosfstools mtools
curl`, caches `build/systemtest/cache` keyed on the files the image is built
from, uploads `build/systemtest/results/` and opens an issue when a nightly
run fails. The tests themselves still run only inside the nested VM. The
workflow has not run on GitHub yet; the same steps were verified on an
Ubuntu 24.04 host.

- System tests run in their own workflow, so a slow or flaky VM boot never
  turns the fast unit suite red. Do not make them a required check until they
  have been stable for a while. The first run on a cache miss also builds the
  Plasma layer, hence the 120-minute job timeout.
- The results directory always includes a `journalctl` export from the VM, so
  a failure is debuggable without rerunning it.
- `run-vm.sh` and `vm/*.sh` are linted with the other shell scripts on every
  push (`unit-tests.yml`).

---

## 8. Layout

```text
tests/
├── unit-tests/              fast, hermetic, no privileges
│   └── test_systemtest_guard.py   the guard refuses to run outside the VM
├── SYSTEM-TESTS.md          this file
└── systemtests/
    ├── README.md
    ├── run-vm.sh            host-side launcher: image, boot, results (no sudo)
    ├── vm/
    │   ├── image.conf       pinned base image (URL + SHA512)
    │   ├── prepare.sh       turns it into the test image (in the VM, once)
    │   ├── prepare-gui.sh   the GUI layer for S5 (in the VM, once)
    │   └── run-in-vm.sh     test runner inside the VM
    ├── conftest.py          guard; btrfs_factory, local_env, deployed_remote,
    │                        remote_env, daemon_env, alice, preserve fixtures
    ├── systemtest_lib.py    loopback Btrfs, BackupEnv (product config into fixtures), trees
    ├── remote_deploy.py     the S2 deployment: admin account, forced-key client
    ├── service_lib.py       busctl client, journal, alice's session agent
    ├── daemon_env.py        BackupEnv that writes the daemon's real config
    ├── s1_btrfs/            send/receive, received_uuid, parents, rollback, retention
    ├── s2_remote/           remote setup, forced key, receiver boundary, transport
    ├── s3_service/          systemd, D-Bus, polkit, timer, journal
    ├── s4_restore/          file/subvolume restore, bootstrap, traversal
    └── s5_gui/              offscreen windows + Plasma tray on Xvfb
```

---

## 9. Implementation order

All of 1–8 are done; the two-VM topology (9) is not.

1. VM image, `run-vm.sh`, the guard, and the `btrfs_fs` fixture — with a
   self-test that the guard refuses to run on the host.
2. **`test_received_uuid_survives_finalize`.** Highest value per line.
3. Rest of S1 (incremental chains, rollback, retention on real subvolumes).
4. S2 on top of a real `setup-remote.sh` deployment.
5. Nightly workflow for S1 + S2.
6. S3, starting with `systemd-analyze verify` and the hardened-unit test.
7. S4 (metadata preservation is easy to get wrong).
8. S5: offscreen windows first, then the Plasma tray on Xvfb.
9. Two-VM topology for release candidates.

---

## 10. Known risks

| Risk | Mitigation |
|---|---|
| A test runs on the developer's machine | the guard in `conftest.py` (§1) aborts outside the marked VM; `run-vm.sh` never uses `sudo` |
| No `/dev/kvm` (nested virtualization off, some CI) | `run-vm.sh` stops with a clear message; TCG fallback only as an explicit, slow opt-in |
| Distribution kernel lacks a Btrfs feature we rely on | pin the image release; check features at session start and fail loudly |
| Loop device or mount leak within a VM run | per-test `losetup -d` of our own device and `umount` in `finally`; the VM is discarded anyway |
| Sparse images filling the VM's memory | images on the VM's disk, never on tmpfs |
| Image drift between local runs and CI | image built from the repository configuration with a pinned release; CI cache keyed on that configuration |
| `plasmashell` startup races | wait for `StatusNotifierWatcher` on the bus instead of sleeping |
| Nightly flakiness ignored | a failure opens an issue; flaky tests are fixed or quarantined, not retried silently |
| The host restricts unprivileged user namespaces (Ubuntu ≥ 23.10, GitHub runners) | no tool that needs them: cloud image + cloud-init instead of mkosi, 9p instead of virtiofsd |
| The pinned image is removed from cloud.debian.org | `vm/image.conf` documents how to move to a newer dated build |
| A test changes shared VM state (sshd keys, ports, the receiver) and fails half-way | such tests restore the state in `finally` (`preserve` fixture); one VM run is still disposable |

---

## 11. Open gaps (strict xfail)

The first full runs found defects; they were fixed together with the tests
(see the git history of this directory). None remain open. A defect found
later and not fixed at once is pinned by a test marked `xfail(strict=True)`
that asserts the correct behavior and turns red once it is fixed, and is
listed here in a table of test, defect and options.

