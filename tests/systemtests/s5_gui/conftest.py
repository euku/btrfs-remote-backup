"""S5 fixtures: the Plasma desktop and the tray, started in alice's session."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from gui_lib import Desktop

RESULTS = Path("/srv/brb-results")


@pytest.fixture(scope="session")
def desktop(alice):
    desktop = Desktop(alice)
    desktop.start()
    try:
        yield desktop
    finally:
        desktop.stop()


@pytest.fixture
def tray(desktop, daemon_env, request):
    """The tray applet, started after the daemon of this test is up."""
    daemon_env.start()
    desktop.start_tray()
    try:
        yield desktop.tray_item()
    finally:
        # A screenshot of the Xvfb display, for humans, when a test failed.
        report = getattr(request.node, "rep_call", None)
        if report is not None and report.failed and RESULTS.is_dir():
            shot = Path(f"/tmp/brb-{request.node.name}.png")
            desktop.screenshot(str(shot))
            if shot.exists():
                shutil.copy(shot, RESULTS / shot.name)
        desktop.shell("pkill -u $(id -u) -f btrfs-remote-backup-tray; true")


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = yield
    setattr(item, f"rep_{report.when}", report)
    return report
