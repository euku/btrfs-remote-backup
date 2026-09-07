# System tests

End-to-end tests against **real** Btrfs filesystems, **real** SSH and a **real**
KDE session — the things the unit suite deliberately fakes.

**Not implemented yet.** The design, tiers, fixtures and CI strategy are in
[`../SYSTEM-TESTS.md`](../SYSTEM-TESTS.md); scope boundaries versus the unit
suite are in [`../TEST-SCOPES.md`](../TEST-SCOPES.md).

These tests need root (loop devices, `mount`, `btrfs`), so they are excluded
from the default `pytest` run — `testpaths` points at `tests/unit-tests`, and
every system test additionally carries `@pytest.mark.systemtest`.

Once implemented, run them explicitly:

```bash
sudo -E env "PATH=$PATH" pytest tests/systemtests -m systemtest
```
