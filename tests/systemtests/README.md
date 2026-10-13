# System tests

End-to-end tests against **real** Btrfs filesystems, **real** SSH, a **real**
systemd/D-Bus/polkit stack and a **real** KDE session — the things the unit
suite deliberately fakes.

**Not implemented yet.** The design, tiers, fixtures and CI strategy are in
[`../SYSTEM-TESTS.md`](../SYSTEM-TESTS.md).

These tests never modify the machine that runs them. They run as root, but
only inside a disposable VM that a launcher boots as the invoking user; a guard
in `conftest.py` refuses to run anywhere else. They are also excluded from the
default `pytest` run — `testpaths` points at `tests/unit-tests`, and every
system test carries `@pytest.mark.systemtest`.

Once implemented, run them with:

```bash
tests/systemtests/run-vm.sh
```
