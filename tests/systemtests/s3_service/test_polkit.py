"""S3: polkit is the local authorization boundary of the daemon's D-Bus API.

alice calls from her active local seat session (allow_active applies); bob is
an ordinary user without a local session (allow_any/allow_inactive apply).
Neither is an administrator.  No test-only polkit rule is installed.
"""

from __future__ import annotations

import pytest
from service_lib import CONFIG, call, runs, status, wait_for_runs

pytestmark = pytest.mark.systemtest

DENIED = ("AccessDenied", "NotAuthorized", "not authorized")


def denied(result) -> bool:
    return not result.ok and any(word in result.error for word in DENIED)


def test_alice_has_an_active_local_session(alice):
    # Positive control for everything below: polkit must see alice's calls
    # as coming from an active, local, seat-bound user session.
    props = alice.session_properties()
    assert props["Active"] == "yes", props
    assert props["Class"] == "user"
    assert props["Seat"] == "seat0"
    assert props["Remote"] == "no"
    code, out, err = alice.run_shell(
        "pkcheck --action-id io.github.euku.btrfsremotebackup.backup-now --process $$"
    )
    assert code == 0, (out, err)


def test_polkit_allows_backup_for_active_session(daemon_env, alice):
    daemon_env.start()
    result = alice.call("StartBackup", "asb", 0, "false")
    assert result.ok and result.data is True, result.error
    [record] = wait_for_runs(1)
    assert record["status"] == "success", record


def test_polkit_denies_backup_without_active_session(daemon_env):
    daemon_env.start()
    for method, signature, args in [
        ("StartBackup", "asb", (0, "false")),
        ("CancelBackup", "", ()),
        ("Pause", "i", (60,)),
    ]:
        result = call(method, signature, *args, user="bob")
        assert denied(result), (method, result)
    assert runs() == []
    assert status()["state"] == "idle"


@pytest.mark.parametrize(
    "method, signature, args",
    [
        ("SetSchedule", "ss", ("hourly", "")),
        ("SetRetention", "iiiiiii", (1, 1, 1, 1, 1, 1, 1)),
        ("RestorePaths", "ssassb", ("live", "2026-01-01_00-00-00", 1, "/etc/passwd", "/", "true")),
        ("RestoreSubvolume", "ss", ("live", "2026-01-01_00-00-00")),
        ("BrowseSnapshot", "sss", ("live", "2026-01-01_00-00-00", "/")),
    ],
)
def test_polkit_denies_configuration_and_restore(daemon_env, alice, method, signature, args):
    # Restore and configuration need an administrator, even for the active
    # session user; without an authentication agent that is a refusal.
    daemon_env.start()
    for result in (alice.call(method, signature, *args), call(method, signature, *args,
                                                                user="bob")):
        assert denied(result), (method, result)
    assert "keep_all_hours = 1\n" not in CONFIG.read_text()
