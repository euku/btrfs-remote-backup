"""S5: the Qt windows, offscreen, talking to the real daemon from alice's session."""

from __future__ import annotations

import pytest
from service_lib import wait_for_runs

pytestmark = pytest.mark.systemtest

SCRIPT = r'''
import asyncio
import sys

import qasync
from PyQt6.QtWidgets import QApplication

from btrfs_remote_backup.gui.client import DBusBackupClient
from btrfs_remote_backup.gui.tray import TrayApplet

errors = []
sys.excepthook = lambda *exc: errors.append(exc)
app = QApplication([])
loop = qasync.QEventLoop(app)
asyncio.set_event_loop(loop)
loop.set_exception_handler(lambda _loop, context: errors.append(context))


async def main():
    client = DBusBackupClient()
    await client.connect()
    applet = TrayApplet(client, app)
    await applet.refresh()
    actions = {a.text().replace("&", ""): a for a in applet.menu.actions() if a.text()}
    print("MENU", sorted(actions))
    for name in ("action_status", "action_history", "action_restore", "action_settings"):
        getattr(applet, name)()
        await asyncio.sleep(2)
    print("WINDOWS", sorted(applet._windows))
    print("VISIBLE", sorted(n for n, w in applet._windows.items()
                            if getattr(w, "widget", w).isVisible()))
    actions["Back Up Now"].trigger()
    await asyncio.sleep(3)
    print("ERRORS", len(errors))
    for error in errors:
        print(repr(error))


with loop:
    loop.run_until_complete(main())
'''


def test_windows_open_and_the_menu_reaches_the_daemon(daemon_env, alice):
    daemon_env.start()
    code, out, err = alice.run_shell(
        "cd /tmp && QT_QPA_PLATFORM=offscreen python3 - <<'PY'\n" + SCRIPT + "PY\n",
        timeout=180,
    )
    assert code == 0, (out, err)
    lines = dict(line.split(" ", 1) for line in out.splitlines() if " " in line)
    assert "Back Up Now" in lines["MENU"], out
    for window in ("history", "restore", "settings", "status"):
        assert window in lines["WINDOWS"], out
        assert window in lines["VISIBLE"], out
    assert lines["ERRORS"] == "0", out + err
    [record] = wait_for_runs(1)
    assert record["status"] == "success", record
