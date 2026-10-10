# Test scopes

This project has two test suites with deliberately different costs and
guarantees. Knowing which scope a test belongs in is the difference between a
suite that runs in a second on every save and one that needs privileged CI.

| | `tests/unit-tests/` | `tests/systemtests/` |
|---|---|---|
| **Question answered** | "Is the logic right?" | "Does it actually work?" |
| **Subprocesses** | faked (`FakeRunner`) | real `btrfs`, `ssh`, `rsync` |
| **Filesystem** | `tmp_path`, ordinary dirs | real Btrfs on loopback images |
| **Privileges** | none | root (loop devices, mount, btrfs) |
| **Network** | none | real SSH to localhost / a container |
| **Runtime** | ~1.5 s for ~450 tests | minutes |
| **Runs on** | every push, 3 Python versions | nightly + on demand |
| **Status** | ✅ implemented | 📋 designed, see [SYSTEM-TESTS.md](SYSTEM-TESTS.md) |

The guiding rule: **a bug should be caught by the cheapest scope that can catch
it.** Retention arithmetic does not need a real filesystem; whether `btrfs send
-p` accepts our parent does.

---

## 1. Unit tests — `tests/unit-tests/`

Fast, hermetic, no privileges. Every subprocess goes through `Runner`, which the
`FakeRunner` fixture replaces, so the full backup flow can be exercised on any
machine — including rollback paths that are hard to provoke for real.

### What is in scope

| File | Covers | Notable cases |
|---|---|---|
| `test_retention.py` | tiered retention as a pure function | thinning to one per day, tier limits, protected snapshots, determinism regardless of input order |
| `test_parents.py` | incremental parent resolution | newest common UUID, renamed directories still match, **same name + different UUID must not match** |
| `test_config.py` | TOML schema and validation | defaults, duplicate source names, relative paths, bad enum values |
| `test_btrfs_parsing.py` | `btrfs subvolume show` parsing | sender vs. receiver identity, `-` meaning "unset" |
| `test_snapshots`\* | timestamp naming | round-trip, rejecting non-snapshot directories |
| `test_state.py` | SQLite inventory and history | idempotent upserts, per-location isolation, last successful run |
| `test_lock.py` | `flock` run lock | second holder rejected, release is idempotent |
| `test_transfer.py` | pipeline construction and execution | compression only when remote, **send vs. receive failures distinguishable** |
| `test_remote.py` | destination backends | sudo vs. helper, quoting, injection attempt stays one argument |
| `test_job.py` | full job flow with fakes | incremental vs. full, rollback on failure, retention integration, progress callbacks |
| `test_cli.py` | CLI surface | exit codes, dry-run, lock conflict |
| `test_manager.py` | daemon job manager | one-job-at-a-time, cancel, pause expiry, state transitions |
| `test_dbus_service.py` | daemon API + wire contract | authorisation per action, marshalling, **introspection signatures** |
| `test_scheduler.py` | schedule translation | `OnCalendar` drop-in resets before setting, AC/metered conditions |
| `test_daemon_main.py` | `--oneshot` | notification policy, skipping when paused or on battery |
| `test_presenter.py` | tray presentation | icon/status per state, staleness, humanised ages and sizes |
| `test_gui_helpers.py` | GUI formatting | Dolphin-style sort order, snapshot labels |
| `test_remote_helper.py` | the remote helper script | path confinement, **six command-injection vectors**, verb allow-list |

\* covered inside `test_btrfs_parsing.py`.

### What is deliberately out of scope

- Whether `btrfs send -p` actually accepts a parent we resolved (needs real btrfs).
- Whether a received subvolume really keeps its `received_uuid` (needs real btrfs).
- Whether sshfs mounts and rsync preserve xattrs (needs real mounts).
- Whether the systemd units start, or polkit grants what we expect.
- Whether the tray icon renders and reacts in a real Plasma session.

All of these belong to the system tests.

### Conventions

- **Presentation logic is Qt-free** (`gui/presenter.py`, the `format_*`/`sort_*`
  helpers) so it is testable without a display; Qt classes are thin views.
- **Daemon logic lives in `daemon/api.py`**, not in `dbus_service.py`, because
  dbus-fast's `@method` decorator discards the function body — decorated methods
  cannot be called in-process at all.
- **Pure functions where possible**: retention and parent resolution take data
  and return decisions, with `now` injected rather than read from the clock.
- **No test writes outside `tmp_path`.**

### Running

```bash
pytest tests/unit-tests          # all of it, ~1.5 s
pytest tests/unit-tests -k retention
pytest tests/unit-tests -x -q    # stop at the first failure
```

---

## 2. System tests — `tests/systemtests/`

Real Btrfs filesystems on loopback images, real `btrfs send | ssh btrfs
receive`, real systemd units where available. These answer the questions unit
tests structurally cannot, and they are the only place a wrong assumption about
btrfs itself will surface.

Design, tiers and CI strategy: **[SYSTEM-TESTS.md](SYSTEM-TESTS.md)**.

### Scope summary

| Tier | Needs | Example checks |
|---|---|---|
| **S1 — Btrfs core** | root, loop devices | snapshot/send/receive round-trip, `received_uuid` survives finalize, incremental parent accepted, corrupted transfer rolls back |
| **S2 — Transport** | + sshd | key-restricted helper works end-to-end, no shell escape, interrupted transfer leaves no partial snapshot |
| **S3 — Service** | + systemd, D-Bus, polkit | unit starts under hardening, timer fires, D-Bus methods reachable, unauthorised caller refused |
| **S4 — Restore** | + sshfs, rsync | file restore preserves ownership/ACLs/xattrs, subvolume restore, bare-metal bootstrap into a fresh filesystem |
| **S5 — GUI** | + Plasma, Xvfb | tray appears, menu actions reach the daemon, icon reflects state |

### Why they are separate

They need `CAP_SYS_ADMIN`, loop devices and a writable `/dev`, so they cannot
run in the same job as the unit tests; they are slow enough that gating every
push on them would hurt; and a flaky mount teardown must not make the fast suite
look red. They run nightly and via `workflow_dispatch`, and are marked so they
never execute accidentally:

```bash
pytest tests/systemtests -m systemtest     # explicit opt-in, needs root
sudo tests/systemtests/run.sh              # sets up loop devices first
```

---

## 3. Coverage expectations

Not a percentage target — a rule about *where* coverage must exist:

1. **Every data-transforming function has unit tests** (retention, parents,
   config, parsing, presentation).
2. **Every destructive operation has a rollback test** — anything that deletes a
   subvolume or writes to the destination.
3. **Every security boundary has an attack test**: the remote helper (injection,
   traversal, verb allow-list), restore paths (traversal), remote command
   construction (quoting), and D-Bus methods (authorisation).
4. **Every btrfs assumption has a system test**, because a fake cannot tell us
   whether the kernel agrees with us.

Regressions get a test at the scope that would have caught them, added in the
same change as the fix.
