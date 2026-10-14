"""S5: the tray applet on a real Plasma StatusNotifierWatcher (Xvfb).

Asserted over D-Bus, not pixels: the item's registration, icon name and menu
are D-Bus properties, so theme, font and scaling cannot make the tests flaky.
The decisions behind them (which icon, which menu entries) are unit-tested in
gui/presenter.py; this tier proves the plumbing.
"""

from __future__ import annotations

import time

import pytest
from gui_lib import ITEM_IFACE
from service_lib import DAEMON, call, wait_for_runs
from systemtest_lib import run, wait_for, write_random

pytestmark = pytest.mark.systemtest

RUNNING_ICON = "view-refresh-symbolic"


def icon_name(desktop, item) -> str:
    service, path = item
    return desktop.get_property(service, path, ITEM_IFACE, "IconName")


def test_tray_item_registers(desktop, tray):
    service, path = tray
    assert any(entry.startswith(service) for entry in desktop.registered_items())
    assert desktop.get_property(service, path, ITEM_IFACE, "Id")
    assert desktop.get_property(service, path, ITEM_IFACE, "Status") in ("Active", "Passive")


def test_icon_reflects_state(desktop, tray, daemon_env):
    write_random(daemon_env.live / "data" / "big.bin", 64 * 1024 * 1024)
    daemon_env.write_config(destination={**daemon_env.destination, "bandwidth_limit_kbps": 2048})
    idle_icon = wait_for(lambda: icon_name(desktop, tray), timeout=30, what="an icon name")
    assert idle_icon != RUNNING_ICON
    assert call("StartBackup", "asb", 0, "false").data is True
    wait_for(lambda: icon_name(desktop, tray) == RUNNING_ICON, timeout=30,
             what="the running icon")
    assert call("CancelBackup").data is True
    wait_for(lambda: icon_name(desktop, tray) != RUNNING_ICON, timeout=60,
             what="the icon to leave the running state")


def test_menu_action_starts_backup(desktop, tray):
    service, path = tray
    menu = desktop.get_property(service, path, ITEM_IFACE, "Menu")
    items = wait_for(lambda: desktop.menu_items(service, menu), timeout=30, what="the menu")
    assert "Back Up Now" in items, items
    desktop.click(service, menu, items["Back Up Now"])
    [record] = wait_for_runs(1)
    assert record["status"] == "success", record


def test_notification_when_the_service_is_unreachable(desktop, tray):
    # Back Up Now while the daemon is down is answered with a notification
    # (through org.freedesktop.Notifications, watched on the session bus).
    service, path = tray
    desktop.shell(
        "rm -f /tmp/brb-notify.log; nohup dbus-monitor --address "
        "unix:path=/run/user/$(id -u)/brb-gui-bus "
        "\"interface='org.freedesktop.Notifications',member='Notify'\" "
        ">/tmp/brb-notify.log 2>&1 &"
    )
    time.sleep(1)
    try:
        run(["systemctl", "stop", DAEMON])
        menu = desktop.get_property(service, path, ITEM_IFACE, "Menu")
        items = wait_for(lambda: desktop.menu_items(service, menu), timeout=30, what="the menu")
        desktop.click(service, menu, items["Back Up Now"])

        def notified():
            _code, log, _err = desktop.shell("cat /tmp/brb-notify.log")
            return "Could not start backup" in log

        wait_for(notified, timeout=30, what="the notification")
    finally:
        desktop.shell("pkill -u $(id -u) dbus-monitor; true")


@pytest.mark.xfail(
    strict=True,
    reason="the Dolphin service menu runs 'btrfs-remote-backup-tray --restore %f', but the "
    "tray has no --restore option (argparse exits with status 2)",
)
def test_dolphin_service_menu_opens_the_restore_browser(desktop, daemon_env):
    from pathlib import Path

    daemon_env.start()
    exec_line = next(
        line.split("=", 1)[1]
        for line in Path("/usr/share/kio/servicemenus/btrfs-remote-backup-restore.desktop")
        .read_text().splitlines() if line.startswith("Exec=")
    )
    command = exec_line.replace('"%f"', f'"{daemon_env.live / "docs"}"')
    desktop.shell(f"nohup {command} >/tmp/brb-servicemenu.log 2>&1 &")

    def browser_window():
        _code, tree, _err = desktop.shell("xwininfo -root -tree")
        return "Restore Files" in tree

    try:
        wait_for(browser_window, timeout=30, what="the restore browser window")
    finally:
        desktop.shell("pkill -u $(id -u) -f 'btrfs-remote-backup-tray --restore'; true")
