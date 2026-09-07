# System tests — design

How to test `btrfs-remote-backup` against **real** Btrfs filesystems, **real**
SSH and, where possible, a **real** KDE Plasma session — locally and on GitHub
Actions.

Status: **design document**. The tiers below are not implemented yet; this is
the plan and the reasoning behind it.

Scope boundaries versus the fast suite: [TEST-SCOPES.md](TEST-SCOPES.md).

---

## 1. Why these are needed

The unit suite fakes every subprocess, which makes it fast and hermetic but
leaves a class of bug structurally invisible. Concretely, these all pass unit
tests and can still be wrong:

- **`btrfs send -p` rejects our parent.** We match local `UUID` to destination
  `received_uuid` and believe that is sufficient. Only the kernel can confirm it.
- **`received_uuid` does not survive finalize.** Our snapshot-then-delete
  workaround exists precisely because a rename loses it. If it ever stopped
  working, every *subsequent* backup would silently fall back to a full send —
  the worst kind of failure, because the current run still looks green.
- **A killed transfer leaves a half-received subvolume** that the next run trips
  over.
- **The hardened systemd unit is too strict** and the daemon cannot actually
  snapshot anything (`ProtectHome=read-only`, `SystemCallFilter`).
- **polkit denies what we expect it to allow**, so the tray's buttons do nothing.
- **rsync loses xattrs/ACLs** on restore, discovered only when someone restores.

Every one of these is a real-filesystem or real-service question.

---

## 2. Test environment: loopback Btrfs

No physical disks and no destructive operations on the host. Each test gets
throwaway filesystems built from sparse files.

```bash
# Source filesystem (what we back up)
truncate -s 2G /tmp/bt-source.img
mkfs.btrfs -q -L bt-source /tmp/bt-source.img
mount -o loop,compress=zstd /tmp/bt-source.img /mnt/bt-source
btrfs subvolume create /mnt/bt-source/@home

# Destination filesystem (where snapshots land)
truncate -s 4G /tmp/bt-dest.img
mkfs.btrfs -q -L bt-dest /tmp/bt-dest.img
mount -o loop /tmp/bt-dest.img /mnt/bt-dest
```

Notes that matter in practice:

- **Sparse files** (`truncate`, not `dd`) keep the images cheap; a 4 GB image
  costs only what is written.
- The destination must be **larger than the source**, since it holds several
  snapshots.
- `mkfs.btrfs` needs ≥ ~110 MB; 2 GB gives room for realistic multi-snapshot
  histories.
- Always `umount` before deleting the image, or the loop device leaks. Teardown
  must be in a fixture `finally`, not at the end of the test body.

### pytest fixtures

```python
@pytest.fixture(scope="session")
def require_root():
    if os.geteuid() != 0:
        pytest.skip("system tests need root for loop devices and mount")

@pytest.fixture
def btrfs_fs(tmp_path, require_root):
    """A freshly formatted, mounted Btrfs filesystem, destroyed afterwards."""
    image = tmp_path / "fs.img"
    mountpoint = tmp_path / "mnt"
    mountpoint.mkdir()
    subprocess.run(["truncate", "-s", "2G", image], check=True)
    subprocess.run(["mkfs.btrfs", "-q", image], check=True)
    subprocess.run(["mount", "-o", "loop", image, mountpoint], check=True)
    try:
        yield mountpoint
    finally:
        subprocess.run(["umount", "-l", mountpoint], check=False)
```

Use `umount -l` in teardown: a lazy unmount still succeeds when a test left a
file handle open, which keeps one failure from cascading into the whole session.

---

## 3. Test tiers

Ordered by the infrastructure they need, so a partial environment can still run
the lower tiers.

### S1 — Btrfs core (root + loop devices)

The heart of the matter. No network.

| Test | Asserts |
|---|---|
| `test_full_send_roundtrip` | file contents identical after send/receive |
| `test_received_uuid_survives_finalize` | destination snapshot's `received_uuid` == source `UUID` **after** the snapshot-then-delete step |
| `test_incremental_send_accepted` | second run uses `-p` and the kernel accepts it |
| `test_incremental_chain_of_five` | five successive runs stay incremental; no silent full send |
| `test_only_changed_data_transferred` | incremental stream is much smaller than the full one |
| `test_parent_missing_locally` | falls back per `allow_full_send` policy rather than failing mid-transfer |
| `test_killed_transfer_rolls_back` | SIGKILL mid-send leaves no snapshot in the destination and no stale transfer subvolume |
| `test_retention_deletes_real_subvolumes` | pruning actually frees space (`btrfs filesystem usage`) |
| `test_readonly_snapshot_is_readonly` | writes to a snapshot fail |
| `test_nested_subvolumes` | nested subvolumes behave as documented |

`test_received_uuid_survives_finalize` is the single most valuable test in the
project: it guards the one workaround whose failure is silent.

### S2 — Transport (+ sshd)

Real SSH to `localhost`, with a generated key and the helper installed.

| Test | Asserts |
|---|---|
| `test_send_over_ssh` | round-trip through a real `ssh` pipe |
| `test_helper_restricted_key` | key with `command="…helper"` can back up but **cannot** get a shell (`ssh … /bin/sh` fails) |
| `test_helper_rejects_paths_outside_root` | over a real connection, not just locally |
| `test_injection_over_ssh` | a snapshot path containing `; touch /tmp/pwned` does nothing |
| `test_connection_drop_mid_transfer` | killing sshd mid-stream fails cleanly and rolls back |
| `test_compressed_transfer` | zstd path produces identical data |

### S3 — Service (+ systemd, D-Bus, polkit)

Needs a container with systemd as PID 1, or a VM.

| Test | Asserts |
|---|---|
| `test_daemon_starts_under_hardening` | the unit's `ProtectSystem=strict` etc. still permit snapshotting |
| `test_dbus_methods_reachable` | `busctl call org.btrfs.RemoteBackup1 … GetStatus` |
| `test_timer_triggers_backup` | override the timer to `OnCalendar=*:*:0/10`, wait, assert a snapshot appeared |
| `test_persistent_catchup` | stop the timer past its window, restart, confirm the missed run happens |
| `test_polkit_denies_unauthorised` | a non-admin caller cannot `SetSchedule` |
| `test_cancel_during_transfer` | `CancelBackup` stops a real transfer and rolls back |

### S4 — Restore (+ sshfs, rsync)

| Test | Asserts |
|---|---|
| `test_browse_remote_snapshot` | sshfs mount lists the real tree, and is unmounted afterwards |
| `test_restore_preserves_metadata` | ownership, mode, ACLs, xattrs and hardlinks survive |
| `test_restore_sparse_file` | sparseness preserved |
| `test_restore_subvolume_roundtrip` | reverse send produces a byte-identical subvolume |
| `test_bootstrap_into_fresh_filesystem` | bare-metal path reconstructs a bootable-looking tree |
| `test_traversal_blocked_for_real` | `../../etc/passwd` cannot be read through a real mount |

### S5 — GUI (+ Plasma, Xvfb) — see §5

---

## 4. Running in GitHub Actions

### Do loop devices work on GitHub runners?

**Yes.** Standard `ubuntu-latest` runners are full VMs, not containers: the job
user has passwordless `sudo`, `/dev/loop*` exists, `losetup` works, and the
kernel has btrfs (`modprobe btrfs`, or it is built in). `mkfs.btrfs` comes from
`btrfs-progs`. This is the key enabler — S1, S2 and S4 need no special
infrastructure.

**systemd (S3) is the awkward one**, because the runner's own init is in use and
you cannot easily run a second systemd as PID 1. Options, in order of preference:

1. **A privileged container with systemd** (`jrei/systemd-ubuntu` or a Fedora
   image), started with `--cgroupns=host -v /sys/fs/cgroup:/sys/fs/cgroup:rw`.
   Works, but is fiddly with cgroup v2.
2. **A nested VM** (`vagrant` + libvirt, or `runs-on: macos` with nested virt) —
   most faithful, slowest.
3. **Test the units without systemd**: parse them with `systemd-analyze verify`,
   and run the daemon directly with the same `RestrictAddressFamilies` etc.
   applied via `systemd-run --scope`. Cheap, and catches most unit-file errors.

Recommendation: **(3) for every nightly run, (1) for a weekly deeper run.**

### Workflow sketch

```yaml
name: System tests

on:
  schedule: [{ cron: "0 3 * * *" }]     # nightly
  workflow_dispatch:
    inputs:
      tier: { description: "s1|s2|s3|s4|s5|all", default: "s1" }

jobs:
  btrfs:
    name: S1 + S2 — Btrfs and transport
    runs-on: ubuntu-latest
    timeout-minutes: 30
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with: { python-version: "3.11" }

      - name: Install system dependencies
        run: |
          sudo apt-get update -qq
          sudo apt-get install -y -qq btrfs-progs openssh-server sshfs rsync zstd

      - name: Verify btrfs and loop devices are usable
        run: |
          sudo modprobe btrfs || true
          sudo losetup -f
          mkfs.btrfs --version

      - name: Set up passwordless SSH to localhost
        run: |
          ssh-keygen -t ed25519 -N "" -f ~/.ssh/id_test
          cat ~/.ssh/id_test.pub >> ~/.ssh/authorized_keys
          chmod 600 ~/.ssh/authorized_keys
          sudo systemctl start ssh
          ssh -o StrictHostKeyChecking=no -i ~/.ssh/id_test localhost true

      - name: Install package
        run: pip install -e '.[dev]'

      - name: Run system tests
        run: sudo -E env "PATH=$PATH" pytest tests/systemtests -m systemtest -v

      - name: Collect diagnostics on failure
        if: failure()
        run: |
          sudo dmesg | tail -100
          sudo losetup -a
          mount | grep btrfs || true
```

Practical notes:

- **`sudo -E env "PATH=$PATH"`** preserves the virtualenv; plain `sudo pytest`
  would use the system Python and fail to import the package.
- **Clean up loop devices between tests** — runners have a finite number, and a
  leak makes later tests fail confusingly. A session-scoped fixture that runs
  `losetup -D` at teardown is worth having.
- **Do not use `/tmp` for images if it is a tmpfs**: a 4 GB sparse image on a
  RAM-backed filesystem will exhaust the runner. Use `$RUNNER_TEMP` (real disk).
- Runners have ~14 GB free; total image size should stay well under that.

---

## 5. Can we run the GUI in a KDE environment?

**Yes, with caveats.** Three approaches, from cheapest to most faithful.

### (a) Offscreen Qt — cheap, no desktop

```bash
QT_QPA_PLATFORM=offscreen pytest tests/systemtests/gui
```

Qt renders into memory with no display server. Enough to instantiate widgets,
click buttons via `QTest`, and assert the model updates. **But there is no
system tray**, so the one thing most worth testing — the tray icon — is exactly
what this cannot cover.

Good for: the restore browser, settings and history windows.

### (b) Xvfb + a real Plasma shell — the useful middle ground

```yaml
- name: Install Plasma (minimal) and Xvfb
  run: |
    sudo apt-get install -y -qq \
      xvfb plasma-workspace kwin-x11 dbus-x11 \
      python3-pyqt6 libnotify-bin

- name: Start a session and Plasma
  run: |
    export DISPLAY=:99
    Xvfb :99 -screen 0 1280x1024x24 &
    sleep 2
    eval "$(dbus-launch --sh-syntax)"
    echo "DBUS_SESSION_BUS_ADDRESS=$DBUS_SESSION_BUS_ADDRESS" >> $GITHUB_ENV
    echo "DISPLAY=:99" >> $GITHUB_ENV
    plasmashell --replace &
    sleep 15        # plasmashell is slow to register its StatusNotifierHost
```

This gives a real `org.kde.StatusNotifierWatcher` on the session bus, which is
what makes tray testing meaningful:

| Test | How |
|---|---|
| tray item registers | `busctl --user call org.kde.StatusNotifierWatcher … RegisteredStatusNotifierItems` contains our item |
| icon reflects state | read the item's `IconName` property over D-Bus, drive the daemon, assert it changes |
| menu actions work | call `com.canonical.dbusmenu` `Event` on the item's menu, assert the daemon received `StartBackup` |
| notifications appear | subscribe to `org.freedesktop.Notifications` and assert on the payload |

The trick that makes this robust: **assert over D-Bus, not over pixels.** The
StatusNotifierItem protocol exposes icon name, status and menu structure as
properties, so tests read those instead of screenshotting. That removes theme,
font and scaling flakiness entirely.

Screenshots (`import -window root`) are still worth capturing as failure
artifacts for humans.

### (c) Full Plasma in a container / VM — highest fidelity

`kdeneon/plasma` images, or openQA (which KDE itself uses) driving a real VM
with fuzzy image matching. Most faithful and the only way to catch genuine
visual regressions, but heavy, slow, and image-matching is inherently
maintenance-hungry. Reserve for release candidates, if at all.

### Recommendation

| Layer | Approach | When |
|---|---|---|
| Presenter logic | plain unit tests, no Qt | every push (already done) |
| Windows and dialogs | (a) offscreen Qt | every push, once implemented |
| Tray registration, icon, menu | (b) Xvfb + plasmashell, asserted over D-Bus | nightly |
| Visual appearance | (c) manual, or openQA | before releases |

The important design consequence, already reflected in the code: because
`gui/presenter.py` is Qt-free, the *decisions* ("which icon, which tooltip,
which menu items") are tested cheaply and thoroughly, and the expensive Plasma
tests only need to prove the **plumbing** — that the decision reaches the
screen. That keeps tier (b) small.

---

## 6. Proposed layout

```
tests/
├── TEST-SCOPES.md
├── SYSTEM-TESTS.md          (this file)
├── unit-tests/              fast, hermetic, no privileges
└── systemtests/
    ├── conftest.py          btrfs_fs, ssh_server, daemon, plasma_session fixtures
    ├── run.sh               local entry point: checks deps, then runs pytest as root
    ├── s1_btrfs/            send/receive, uuid, retention, rollback
    ├── s2_transport/        ssh, helper confinement
    ├── s3_service/          systemd, D-Bus, polkit
    ├── s4_restore/          sshfs, rsync, bootstrap
    └── s5_gui/              offscreen widgets + Plasma tray
```

All system tests carry `@pytest.mark.systemtest` (registered in
`pyproject.toml`), so `pytest` at the repo root never picks them up by accident;
`testpaths` is already narrowed to `tests/unit-tests`.

---

## 7. Implementation order

1. **S1 fixtures + `test_received_uuid_survives_finalize`.** Highest value per
   line: it guards the silent-failure workaround.
2. Rest of S1 (incremental chains, rollback, retention against real subvolumes).
3. S2, reusing the S1 fixtures with a real sshd.
4. Nightly workflow running S1 + S2.
5. S4 (restore fidelity — metadata preservation is easy to get wrong).
6. S3 via `systemd-analyze verify` first, containerised systemd later.
7. S5(a) offscreen, then S5(b) Plasma-on-Xvfb.

---

## 8. Known risks

| Risk | Mitigation |
|---|---|
| Loop device exhaustion on runners | session fixture releases them; `losetup -D` in teardown |
| Leaked mounts wedging a run | `umount -l` in `finally`; the job is ephemeral anyway |
| `/tmp` on tmpfs filling RAM | put images in `$RUNNER_TEMP` |
| GitHub kernel lacks a btrfs feature | pin what we rely on; assert with `btrfs inspect-internal` at session start and skip loudly |
| plasmashell startup races | wait for `StatusNotifierWatcher` on the bus rather than `sleep` |
| Nightly flakiness ignored | system-test failures open an issue automatically; never gate PRs on them until stable |
