# System tests

End-to-end tests against **real** Btrfs filesystems, **real** SSH, a **real**
systemd/D-Bus/polkit stack and a **real** KDE Plasma session — the things the
unit suite deliberately fakes. The design, tiers and reasoning are in
[`../SYSTEM-TESTS.md`](../SYSTEM-TESTS.md).

These tests never modify the machine that runs them. They run as root, but
only inside a disposable QEMU/KVM guest that a launcher boots as the invoking
user; a guard in `conftest.py` refuses to run anywhere else. They are also
excluded from the default `pytest` run — `testpaths` points at
`tests/unit-tests`, and every system test carries `@pytest.mark.systemtest`.

## Prerequisites (one-time, by you)

- QEMU and the image tools, e.g. on Debian/Ubuntu:
  `sudo apt-get install qemu-system-x86 qemu-utils dosfstools mtools curl`
- read/write access to `/dev/kvm` (usually membership in the `kvm` group)

`run-vm.sh` checks both and stops with a hint; it never installs anything and
never calls `sudo`.

## Running

```bash
tests/systemtests/run-vm.sh              # S1–S4
tests/systemtests/run-vm.sh s1 s2        # selected tiers
tests/systemtests/run-vm.sh -k uuid s1   # extra pytest selection
tests/systemtests/run-vm.sh --gui        # S1–S5 (S5 needs the GUI image layer)
tests/systemtests/run-vm.sh --shell      # interactive VM, root on the serial console
```

The first run downloads a pinned Debian 13 cloud image and prepares the test
image; both are cached in `build/systemtest/cache/`. Results of the last run —
`junit.xml`, `pytest.log`, `install.log`, the guest journal and serial console
— are in `build/systemtest/results/`.

| Tier | Directory | Needs |
|---|---|---|
| S1 | `s1_btrfs/` | loopback Btrfs; the real job manager, local destination |
| S2 | `s2_remote/` | + sshd; the product's remote setup through an admin account |
| S3 | `s3_service/` | + the installed daemon, systemd, D-Bus, polkit, a seat session |
| S4 | `s4_restore/` | + rsync, GNU tar |
| S5 | `s5_gui/` | + Xvfb, Plasma (`--gui`) |

## Known gaps

Tests marked `xfail(strict=True)` describe the correct behavior of something
the product does not do yet; the reason names the defect. They turn red the
moment the defect is fixed — then drop the marker. See
[`../SYSTEM-TESTS.md`](../SYSTEM-TESTS.md) §11.
