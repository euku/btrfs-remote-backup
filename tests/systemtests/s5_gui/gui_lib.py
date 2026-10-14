"""S5 helpers: a Plasma desktop on Xvfb inside alice's active seat session.

Everything GUI runs as alice, started by her session agent (see
``service_lib.SessionAgent``), so the tray's D-Bus calls reach polkit from an
active local session.  The desktop gets its own Xvfb display and its own
session bus; nothing touches a real display or session.  Probes of the
session bus run as alice too: a session bus only admits its own user.
"""

from __future__ import annotations

import json
import shlex
import time

from service_lib import SessionAgent

DISPLAY = ":99"
BUS = "unix:path=/run/user/$(id -u)/brb-gui-bus"

ENV = (
    f"export DISPLAY={DISPLAY}; "
    f"export DBUS_SESSION_BUS_ADDRESS={BUS}; "
    # What a Plasma session sets; Qt's built-in KDE theme (and with it the
    # Breeze icon theme) needs KDE_SESSION_VERSION.
    "export XDG_CURRENT_DESKTOP=KDE KDE_FULL_SESSION=true KDE_SESSION_VERSION=6 "
    "XDG_SESSION_TYPE=x11; "
    "export QT_QUICK_BACKEND=software QT_XCB_GL_INTEGRATION=none LIBGL_ALWAYS_SOFTWARE=1; "
)

WATCHER = "org.kde.StatusNotifierWatcher"
ITEM_IFACE = "org.kde.StatusNotifierItem"
DBUSMENU = "com.canonical.dbusmenu"


class Desktop:
    """Xvfb, a session bus, kded6 and plasmashell, run by alice."""

    def __init__(self, agent: SessionAgent) -> None:
        self.agent = agent

    def shell(self, script: str, timeout: float = 120) -> tuple[int, str, str]:
        answer = self.agent.run_shell(ENV + script, timeout=timeout)
        assert answer is not None, "the session agent did not answer"
        return answer

    def start(self) -> None:
        code, out, err = self.shell(
            "set -e\n"
            "cd ~\n"
            f"nohup Xvfb {DISPLAY} -screen 0 1280x800x24 -nolisten tcp "
            ">/tmp/brb-xvfb.log 2>&1 &\n"
            "for i in $(seq 50); do xdpyinfo >/dev/null 2>&1 && break; sleep 0.2; done\n"
            "rm -f /run/user/$(id -u)/brb-gui-bus\n"
            f"dbus-daemon --session --fork --address={BUS} >/dev/null\n"
            # Infrastructure only: with the KDE platform theme kded6 never got
            # as far as claiming its names in this minimal session.  The tray,
            # which is under test, keeps the KDE theme (and so Breeze icons).
            "QT_QPA_PLATFORMTHEME=generic nohup kded6 >/tmp/brb-kded.log 2>&1 &\n"
            "QT_QPA_PLATFORMTHEME=generic nohup plasmashell --no-respawn "
            ">/tmp/brb-plasmashell.log 2>&1 &\n"
        )
        assert code == 0, (out, err)
        # kded6 claims the watcher's name early but loads the module behind it
        # only on demand; a Plasma session start would load it, so do what
        # that would do -- through the same connection, which also serves
        # kded's own /kded object.
        self.wait_for_name(WATCHER, timeout=180)
        self.busctl("call", WATCHER, "/kded", "org.kde.kded6", "loadModule", "s",
                    "statusnotifierwatcher")
        deadline = time.monotonic() + 60
        while True:
            try:
                self.watcher_path()
                break
            except AssertionError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.5)

    def stop(self) -> None:
        self.shell(
            "pkill -u $(id -u) -f btrfs-remote-backup-tray; pkill -u $(id -u) plasmashell; "
            "pkill -u $(id -u) kded6; pkill -u $(id -u) -f 'dbus-daemon --session'; "
            "pkill -u $(id -u) Xvfb; true"
        )

    # ---- the session bus ---------------------------------------------------

    def busctl(self, *args: object, options: tuple[str, ...] = (), check: bool = True) -> str:
        code, out, err = self.shell(
            # "--" ends the options: negative numbers (GetLayout's depth -1)
            # are arguments.
            f"busctl --address={BUS} --json=short {' '.join(options)} -- "
            + " ".join(shlex.quote(str(a)) for a in args)
        )
        if check:
            assert code == 0, (args, out, err)
        return out if code == 0 else ""

    def has_name(self, name: str) -> bool:
        return name in self.busctl("list", options=("--acquired",), check=False)

    def wait_for_name(self, name: str, timeout: float = 60) -> None:
        deadline = time.monotonic() + timeout
        while not self.has_name(name):
            if time.monotonic() > deadline:
                _code, logs, _err = self.shell(
                    "tail -n 40 /tmp/brb-plasmashell.log /tmp/brb-kded.log"
                )
                raise AssertionError(f"{name} did not appear on the session bus\n{logs}")
            time.sleep(0.5)

    def get_property(self, service: str, path: str, iface: str, name: str):
        out = self.busctl("get-property", service, path, iface, name)
        return json.loads(out)["data"]

    def watcher_path(self) -> str:
        """Object path of the StatusNotifierWatcher (kded6 exports it as a module)."""
        code, out, err = self.shell(f"busctl --address={BUS} --list tree {WATCHER}")
        assert code == 0, (out, err)
        for path in out.split():
            if not path.startswith("/"):
                continue
            introspection = self.shell(
                f"busctl --address={BUS} introspect {WATCHER} {path}"
            )[1]
            if WATCHER in introspection:
                return path
        raise AssertionError(f"no object implements {WATCHER}:\n{out}")

    def registered_items(self) -> list[str]:
        return self.get_property(
            WATCHER, self.watcher_path(), WATCHER, "RegisteredStatusNotifierItems"
        )

    # ---- the tray ------------------------------------------------------------

    def start_tray(self) -> None:
        code, out, err = self.shell(
            "nohup btrfs-remote-backup-tray >/tmp/brb-tray.log 2>&1 &\n"
        )
        assert code == 0, (out, err)

    def tray_item(self, timeout: float = 60) -> tuple[str, str]:
        """(bus name, object path) of the tray's StatusNotifierItem."""
        _code, pid, _err = self.shell("pgrep -u $(id -u) -f btrfs-remote-backup-tray | head -1")
        pid = pid.strip()
        deadline = time.monotonic() + timeout
        while True:
            for item in self.registered_items():
                service, _, path = item.partition("/")
                path = "/" + path if path else "/StatusNotifierItem"
                owner_pid = self.busctl(
                    "call", "org.freedesktop.DBus", "/org/freedesktop/DBus",
                    "org.freedesktop.DBus", "GetConnectionUnixProcessID", "s", service,
                    check=False,
                )
                if owner_pid and str(json.loads(owner_pid)["data"][0]) == pid:
                    return service, path
            if time.monotonic() > deadline:
                _c, log, _e = self.shell("tail -n 40 /tmp/brb-tray.log")
                raise AssertionError(f"the tray item did not register (pid {pid})\n{log}")
            time.sleep(0.5)

    def menu_items(self, service: str, menu_path: str) -> dict[str, int]:
        """Labels of the tray menu's entries, mapped to their dbusmenu ids."""
        out = self.busctl("call", service, menu_path, DBUSMENU, "GetLayout", "iias", 0, -1, 0)
        _revision, layout = json.loads(out)["data"]
        items: dict[str, int] = {}

        def walk(node) -> None:
            item_id, props, children = node
            label = props.get("label", {}).get("data")
            if label:
                items[label.replace("&", "")] = item_id
            for child in children:
                walk(child["data"])

        walk(layout)
        return items

    def click(self, service: str, menu_path: str, item_id: int) -> None:
        self.busctl("call", service, menu_path, DBUSMENU, "Event", "isvu",
                    item_id, "clicked", "s", "", 0)

    def screenshot(self, path: str) -> None:
        self.shell(f"import -display {DISPLAY} -window root {shlex.quote(path)} || true")
