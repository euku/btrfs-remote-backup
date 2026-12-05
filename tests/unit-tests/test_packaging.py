"""The distribution packages stay in step with the source tree."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SPEC = REPO / "packaging/rpm/btrfs-remote-backup.spec"


def project_version() -> str:
    return tomllib.loads((REPO / "pyproject.toml").read_text())["project"]["version"]


def test_every_place_names_the_same_version():
    version = project_version()
    changelog = (REPO / "debian/changelog").read_text().splitlines()[0]
    assert re.match(rf"btrfs-remote-backup \({re.escape(version)}(-\d+)?\) ", changelog)
    assert re.search(rf"^Version:\s+{re.escape(version)}$", SPEC.read_text(), re.MULTILINE)
    applet = REPO / "data/plasma/plasmoids/io.github.euku.btrfsremotebackup/metadata.json"
    assert json.loads(applet.read_text())["KPlugin"]["Version"] == version
    init = (REPO / "src/btrfs_remote_backup/__init__.py").read_text()
    assert re.search(rf'^__version__ = "{re.escape(version)}"$', init, re.MULTILINE)


def _shipped_sources() -> set[str]:
    sources = set()
    for install in (REPO / "debian").glob("*.install"):
        for line in install.read_text().splitlines():
            if line.startswith("data/"):
                sources.add(line.split()[0].rstrip("/"))
    return sources


@pytest.mark.parametrize(
    "path",
    sorted(
        str(p.relative_to(REPO))
        for folder in ("systemd", "dbus", "polkit", "applications", "notifyrc", "servicemenus")
        for p in (REPO / "data" / folder).iterdir()
    )
    + ["data/plasma/plasmoids/io.github.euku.btrfsremotebackup"],
)
def test_both_packages_ship_every_data_file(path):
    # A new unit, D-Bus, polkit or desktop file must reach both packages.
    assert path in _shipped_sources(), "missing in debian/*.install"
    assert path in SPEC.read_text(), "missing in the RPM spec"


def test_debian_tmpfiles_link_points_to_the_shared_file():
    link = REPO / "debian/btrfs-remote-backup.tmpfiles"
    assert link.is_symlink()
    assert link.resolve() == (REPO / "data/tmpfiles/btrfs-remote-backup.conf").resolve()
