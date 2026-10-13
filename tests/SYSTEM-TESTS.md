# System tests — design

How to test `btrfs-remote-backup` against **real** Btrfs filesystems, **real**
SSH, a **real** systemd/D-Bus/polkit stack and, where possible, a **real** KDE
Plasma session — locally and on GitHub Actions — **without touching the machine
that runs the tests**.

Status: **design document**. Nothing below is implemented yet; this is the plan
and the reasoning behind it.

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

`run-vm.sh` points mkosi's output, cache and workspace directories into
`build/systemtest/` so nothing lands in `~/.cache` or elsewhere.

**Provisioning is separate from running.** Installing QEMU and mkosi, granting
the user access to `/dev/kvm`, and (for unprivileged image builds) subordinate
UID/GID ranges are one-time prerequisites done by the operator — or by the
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
| **Subprocesses** | faked (`FakeRunner`) | real `btrfs`, `ssh`, `sshfs`, `rsync`, `systemctl` |
| **Filesystem** | `tmp_path`, ordinary dirs | real Btrfs on loopback images inside the VM |
| **Privileges** | none | root — inside the VM only |
| **Network** | none | real SSH within the VM |
| **Host modification** | none | none (§1) |
| **Runtime** | ~2 s | minutes |
| **Runs on** | every push, 3 Python versions | nightly + on demand |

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
  `ProtectHome=read-only`, `ReadWritePaths`, `SystemCallFilter=@system-service`,
  the capability bounding set) and the daemon cannot actually snapshot.
- **polkit denies what we expect it to allow**, so the tray's buttons do nothing.
- **rsync or sshfs loses ownership, ACLs, xattrs or hardlinks** on restore —
  discovered only when someone restores.

---

## 4. The test VM

### Image

The image is declared in the repository (`tests/systemtests/vm/`) and built
with [mkosi](https://github.com/systemd/mkosi), which builds without root and
boots images in QEMU. Any tool with the same properties — a pinned cloud image
plus a qcow2 overlay plus cloud-init — would do; the properties matter, not the
tool:

- a pinned distribution release (Debian stable first; Fedora as a second
  target later) with systemd as PID 1, D-Bus, polkit, OpenSSH server,
  `btrfs-progs`, `zstd`, `sshfs`, `rsync`, `acl`, `attr`, Python ≥ 3.11,
  `dbus-fast`, `pytest`, `pytest-asyncio`; for S5 additionally Xvfb,
  `plasma-workspace`, PyQt6 and `qasync`;
- the guard marker `/etc/btrfs-remote-backup-systemtest`;
- an **ephemeral** boot: writes go to an overlay that is thrown away, so every
  run starts from the same clean state;
- the checkout shared **read-only** (virtiofs or 9p) and copied into the VM
  before installing, so `install.sh` never writes into the host's tree;
- one results directory shared read-write for JUnit XML, `journalctl` exports
  and screenshots.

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
| `test_received_uuid_survives_finalize` | final snapshot's `received_uuid` == source snapshot `UUID` **after** finalize; no `incoming/` leftover |
| `test_incremental_send_accepted` | second run sends with `-p` and the kernel accepts it |
| `test_incremental_chain_of_five` | five successive runs stay incremental; no silent full send |
| `test_only_changed_data_transferred` | the incremental stream is much smaller than the full one |
| `test_parent_selected_by_uuid_not_name` | renaming a destination snapshot keeps it a parent; a same-named snapshot with a different UUID is not one |
| `test_parent_missing_needs_full` | with no common parent and `allow_full_send = "never"`/`"ask"` the run reports `NEEDS_FULL` before any stream starts |
| `test_killed_send_rolls_back` | SIGKILL of `btrfs send` mid-stream: no final snapshot, local snapshot rolled back, failure recorded as the **send** stage |
| `test_killed_receive_rolls_back` | the same for `btrfs receive`, recorded as the **receive** stage |
| `test_retention_deletes_real_subvolumes` | pruned snapshots are gone from `btrfs subvolume list` after `btrfs subvolume sync`; the newest snapshot and the current parent survive |
| `test_snapshots_are_readonly` | writes into a local or destination snapshot fail |
| `test_nested_subvolumes` | a nested subvolume inside a source appears as an empty directory in the snapshot (README should state this once the test exists) |

`test_received_uuid_survives_finalize` is the single most valuable test in the
project: it guards the one workaround whose failure is silent. Free space is
not asserted directly: Btrfs releases deleted subvolumes asynchronously, which
makes `filesystem usage` flaky.

### S2 — Remote receiver and transport (+ sshd, real deployment)

`setup-remote.sh` runs for real in the VM; the daemon backs up over SSH to
`localhost` using the root-owned key and known-hosts that setup created.

| Test | Asserts |
|---|---|
| `test_setup_remote_creates_deployment` | account, forced key, sudoers rule, root-owned `receiver.conf`, receiver and prune timer exist with the documented owners and modes (`authorized_keys` 0640 in a 0750 dir) |
| `test_backup_over_ssh` | full, then incremental round-trip through the real forced key → `sudo -n … --stdio` → receiver |
| `test_received_uuid_survives_remote_finalize` | as in S1, but finalized by the receiver |
| `test_forced_key_has_no_shell` | `ssh … /bin/sh`, `ssh -t`, port and agent forwarding all fail with the backup key |
| `test_original_command_rejected` | any non-empty `SSH_ORIGINAL_COMMAND` is refused before reading the protocol |
| `test_invalid_tokens_rejected` | `..`, `/`, `;`, whitespace and over-long fields in `BRB/1` requests are refused; a canary file under `tmp_path` is never created |
| `test_receiver_refuses_unsafe_config` | a `receiver.conf` that is not root-owned or is group/other-writable stops the receiver |
| `test_prune_accepts_no_path` | `PRUNE` only applies the stored policy within the source namespace; it cannot delete an arbitrary snapshot |
| `test_retry_after_lost_response` | dropping the connection after a successful receive, then retrying, yields `ALREADY_COMPLETE` and no duplicate |
| `test_connection_drop_mid_transfer` | killing the SSH session mid-stream fails cleanly; the next run's `RECOVER` removes the stale `incoming/` transaction |
| `test_compressed_transfer` | `compression = "zstd"` and `"auto"` produce identical data; with `zstd` missing on the receiver, `auto` falls back visibly |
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
| `test_daemon_starts_under_hardening` | the hardened daemon unit can snapshot, send and prune with its `ReadWritePaths`, capabilities and `SystemCallFilter` |
| `test_unconfigured_daemon_stays_idle` | with no config the daemon reports "setup required" and takes no snapshot |
| `test_dbus_methods_reachable` | `busctl call org.btrfs.RemoteBackup1 … GetStatus` from an unprivileged user |
| `test_timer_triggers_backup` | a drop-in `OnCalendar=*:*:0/10` makes the timer → `--trigger` → daemon create a snapshot |
| `test_persistent_catchup` | a missed timer window is caught up after restart (`Persistent=true`) |
| `test_trigger_and_manual_share_lock` | a timer run and a D-Bus `StartBackup` during it result in one job, not two |
| `test_polkit_allows_backup_for_active_session` | `StartBackup` succeeds for the active-session user |
| `test_polkit_denies_configuration` | a non-admin caller cannot `SetSchedule`, `SetRetention` or restore |
| `test_cancel_during_transfer` | `CancelBackup` stops a real transfer and rolls back |
| `test_bus_loss_restarts_daemon` | killing the daemon's bus connection makes it exit non-zero and systemd restart it |
| `test_journal_identifiers` | daemon, trigger and CLI log under their documented `SYSLOG_IDENTIFIER`s; user actions carry the audit `MESSAGE_ID` |

### S4 — Restore (+ sshfs, rsync)

| Test | Asserts |
|---|---|
| `test_browse_remote_snapshot` | the sshfs mount lists the real tree and is unmounted afterwards |
| `test_restore_preserves_metadata` | ownership, mode, ACLs, xattrs and hardlinks survive a file restore |
| `test_restore_sparse_file` | sparseness is preserved |
| `test_restore_does_not_overwrite_without_consent` | the default target is a new `Restored …` directory; the live file is untouched |
| `test_restore_subvolume_roundtrip` | reverse send produces a subvolume identical to the snapshot |
| `test_bootstrap_into_fresh_filesystem` | bare-metal bootstrap onto an empty loopback Btrfs reconstructs every source's tree |
| `test_traversal_blocked_for_real` | `../../etc/passwd`-style paths cannot be read or written through a real mount |

### S5 — GUI (+ Xvfb, Plasma)

GUI tests run **inside the VM**, on an Xvfb display and a private session bus
from `dbus-run-session`. They never touch the developer's display, session
bus or Plasma shell.

1. **Offscreen Qt** (`QT_QPA_PLATFORM=offscreen`): instantiate windows and
   dialogs, drive them with `QTest`, assert they call the daemon. No tray.
   Good for the setup wizard, settings, status, history and restore browser.
2. **Xvfb + `plasmashell`** in the VM: a real
   `org.kde.StatusNotifierWatcher` makes tray testing meaningful.

| Test | How |
|---|---|
| tray item registers | `RegisteredStatusNotifierItems` on the watcher contains our item |
| icon reflects state | read the item's `IconName`/`Status` properties over D-Bus, drive the daemon, assert they change |
| menu actions work | send `com.canonical.dbusmenu` `Event` to the item's menu; assert the daemon received `StartBackup` |
| notifications appear | monitor `org.freedesktop.Notifications` on the session bus and assert on the payload |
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
tests/systemtests/run-vm.sh            # build/refresh the image, boot it, run S1–S4
tests/systemtests/run-vm.sh s1 s2      # selected tiers
tests/systemtests/run-vm.sh --gui      # include S5 (larger image)
tests/systemtests/run-vm.sh --shell    # boot the VM interactively for debugging
```

`run-vm.sh` runs as the invoking user and never calls `sudo`. It checks that
QEMU, mkosi and `/dev/kvm` are usable and stops with a hint otherwise. The
image cache and results live in `build/systemtest/` (git-ignored). Inside the
VM, pytest is invoked as `pytest tests/systemtests -m systemtest
--junit-xml=/results/junit.xml`; the guard of §1 makes that the only place it
can run.

Running `pytest` at the repository root never collects system tests:
`testpaths` is `tests/unit-tests`, and every system test also carries
`@pytest.mark.systemtest` (already registered in `pyproject.toml`).

### GitHub Actions

Standard `ubuntu-latest` runners are VMs that expose `/dev/kvm`, so the same
launcher runs in CI. The workflow grants the runner user access to `/dev/kvm`
(a udev rule on the ephemeral runner) and then calls `run-vm.sh` — the tests
themselves still run only inside the nested VM. The sketch is unverified:
when implementing, check how upstream recommends installing a current mkosi
(the PyPI release may lag) and which extra host tools it needs on the runner.

```yaml
name: System tests

on:
  schedule: [{ cron: "0 3 * * *" }]     # nightly
  workflow_dispatch:
    inputs:
      tiers: { description: "s1 s2 s3 s4 s5", default: "s1 s2 s3 s4" }

jobs:
  system:
    runs-on: ubuntu-latest
    timeout-minutes: 45
    steps:
      - uses: actions/checkout@v5

      - name: Allow the runner user to use KVM
        run: |
          echo 'KERNEL=="kvm", GROUP="kvm", MODE="0666", OPTIONS+="static_node=kvm"' \
            | sudo tee /etc/udev/rules.d/99-kvm.rules
          sudo udevadm control --reload-rules && sudo udevadm trigger --name-match=kvm

      - name: Install QEMU and mkosi
        run: |
          sudo apt-get update -qq
          sudo apt-get install -y -qq qemu-system-x86 ovmf
          pipx install mkosi

      - uses: actions/cache@v4
        with:
          path: build/systemtest/cache
          key: systemtest-image-${{ hashFiles('tests/systemtests/vm/**') }}

      - name: Run system tests in the VM
        run: tests/systemtests/run-vm.sh ${{ inputs.tiers || 's1 s2 s3 s4' }}

      - name: Upload results
        if: always()
        uses: actions/upload-artifact@v5
        with:
          name: systemtest-results
          path: build/systemtest/results/
```

- System tests run nightly and on demand, never on every push: they are slow,
  and a flaky VM boot must not turn the fast suite red. Do not gate PRs on them
  until they have been stable for a while.
- The results directory always includes a `journalctl` export from the VM, so
  a failure is debuggable without rerunning it.
- A nightly failure opens an issue automatically.

---

## 8. Layout

```text
tests/
├── unit-tests/              fast, hermetic, no privileges
├── SYSTEM-TESTS.md          this file
└── systemtests/
    ├── README.md
    ├── run-vm.sh            host-side launcher: build image, boot VM, collect results (no sudo)
    ├── vm/                  mkosi configuration for the test image (+ guard marker)
    ├── conftest.py          guard, btrfs_fs, deployed_remote, daemon, plasma_session fixtures
    ├── s1_btrfs/            send/receive, received_uuid, parents, rollback, retention
    ├── s2_remote/           setup-remote.sh, forced key, receiver boundary, transport
    ├── s3_service/          systemd, D-Bus, polkit, journal
    ├── s4_restore/          sshfs, rsync, subvolume restore, bootstrap
    └── s5_gui/              offscreen widgets + Plasma tray on Xvfb
```

---

## 9. Implementation order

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
