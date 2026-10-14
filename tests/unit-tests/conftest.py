"""Shared test fixtures.

A :class:`FakeRunner` stands in for real subprocess execution so the whole
backup flow can be exercised without root, btrfs or a network.
"""

from __future__ import annotations

import io
import shlex
from dataclasses import dataclass, field
from types import SimpleNamespace

import pytest

from btrfs_remote_backup.core.runner import CompletedCommand


@dataclass
class FakeRunner:
    """Records commands and replays scripted responses."""

    dry_run: bool = False
    responses: dict[str, CompletedCommand] = field(default_factory=dict)
    default: CompletedCommand | None = None
    calls: list[list[str]] = field(default_factory=list)
    streams: dict[str, tuple[bytes, int]] = field(default_factory=dict)

    def expect(
        self,
        pattern: str,
        stdout: str = "",
        returncode: int = 0,
        stderr: str = "",
    ) -> None:
        """Register a response for any command containing ``pattern``."""
        self.responses[pattern] = CompletedCommand([], returncode, stdout, stderr)

    def run(self, argv, *, check=True, input_text=None, mutating=True):
        self.calls.append(list(argv))
        rendered = shlex.join(argv)
        for pattern, response in self.responses.items():
            if pattern in rendered:
                result = CompletedCommand(
                    list(argv), response.returncode, response.stdout, response.stderr
                )
                if check and not result.ok:
                    from btrfs_remote_backup.errors import CommandError

                    raise CommandError(list(argv), result.returncode, result.stderr)
                return result
        if self.default is not None:
            return CompletedCommand(
                list(argv), self.default.returncode, self.default.stdout, ""
            )
        return CompletedCommand(list(argv), 0, "", "")

    def expect_stream(self, pattern: str, stdout: bytes, returncode: int = 0) -> None:
        """Register binary output for :meth:`popen` of a command containing ``pattern``."""
        self.streams[pattern] = (stdout, returncode)

    def popen(self, argv):
        """Streamed commands without a scripted output are "not installed"."""
        self.calls.append(list(argv))
        rendered = shlex.join(argv)
        for pattern, (stdout, returncode) in self.streams.items():
            if pattern in rendered:
                return FakeProcess(stdout, returncode)
        raise FileNotFoundError(argv[0])

    def rendered_calls(self) -> list[str]:
        return [shlex.join(call) for call in self.calls]

    def called_with(self, fragment: str) -> bool:
        return any(fragment in call for call in self.rendered_calls())


class FakeProcess:
    """The parts of ``subprocess.Popen`` a streaming reader uses."""

    def __init__(self, stdout: bytes, returncode: int, stderr: bytes = b"") -> None:
        self.stdout = io.BufferedReader(io.BytesIO(stdout))
        self.stderr = io.BytesIO(stderr if returncode == 0 else stderr or b"ERROR: failed")
        self.returncode = returncode
        self.terminated = False

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True


@pytest.fixture
def runner() -> FakeRunner:
    return FakeRunner()


@pytest.fixture(autouse=True)
def isolated_setup_memory(tmp_path_factory, monkeypatch):
    """Keep the remembered setup values of the real user out of every test."""
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.delenv("SUDO_UID", raising=False)
    monkeypatch.delenv("SUDO_GID", raising=False)
    monkeypatch.delenv("PKEXEC_UID", raising=False)
    # Set only inside the daemon unit; code reads it as "in the sandbox".
    monkeypatch.delenv("BTRFS_REMOTE_BACKUP_DAEMON", raising=False)
    # Test runs must never write to the developer's real journal.
    monkeypatch.setenv("BTRFS_REMOTE_BACKUP_NO_JOURNAL", "1")
    return home


@pytest.fixture(autouse=True)
def isolated_systemd(tmp_path_factory, monkeypatch):
    """Keep the scheduler away from the host's systemd and NetworkManager.

    ``write_timer_override`` writes below ``/etc/systemd/system`` and runs
    ``systemctl``; the run conditions ask ``nmcli`` about the host's network.
    Unpatched, a test would reschedule the developer's real timer (or fail
    without root) and pass or fail depending on the machine's network.  The
    network answers mimic a host without NetworkManager.  Tests that need the
    real functions import them directly; this only replaces module attributes.
    """
    from btrfs_remote_backup.daemon import scheduler

    override_dir = tmp_path_factory.mktemp("systemd") / "btrfs-remote-backup.timer.d"
    calls: list[tuple[str, ...]] = []

    def fake_systemctl(*args: str) -> bool:
        calls.append(args)
        return True

    monkeypatch.setattr(scheduler, "OVERRIDE_DIR", override_dir)
    monkeypatch.setattr(scheduler, "OVERRIDE_FILE", override_dir / "override.conf")
    monkeypatch.setattr(scheduler, "systemctl", fake_systemctl)
    monkeypatch.setattr(scheduler, "timer_state", lambda: None)
    monkeypatch.setattr(scheduler, "active_networks", lambda: None)
    monkeypatch.setattr(scheduler, "network_is_metered", lambda: False)
    return SimpleNamespace(override_file=override_dir / "override.conf", systemctl=calls)


@pytest.fixture(autouse=True)
def no_host_disk_meter(monkeypatch):
    """Local destinations would measure the host's disk via /proc and /sys.

    The result would depend on the machine the tests run on.  Tests of the
    meter build fake trees and call ``core.diskio`` directly.
    """
    monkeypatch.setattr(
        "btrfs_remote_backup.core.remote.open_write_meter", lambda _path: None
    )


@pytest.fixture(autouse=True)
def english_locale(monkeypatch, tmp_path_factory):
    """Run every test in English, whatever the developer's locale is.

    Entry points resolve ``language = "auto"`` from the locale and would find
    the German catalogue in ``po/``.  Tests that check translations select
    German themselves; the catalogue is dropped afterwards so it cannot leak.
    """
    import gettext
    import importlib

    from btrfs_remote_backup import i18n

    # ``btrfs_remote_backup.cli.main`` is shadowed by the package's main().
    cli = importlib.import_module("btrfs_remote_backup.cli.main")

    for name in ("LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LANG", "C.UTF-8")
    # The CLI reads the language from /etc/btrfs-remote-backup/config.toml or
    # asks the daemon on the system bus; neither may leak into a test.
    etc = tmp_path_factory.mktemp("etc")
    monkeypatch.setattr(cli, "DEFAULT_CONFIG_PATH", etc / "config.toml")
    monkeypatch.setattr(cli, "_daemon_language", lambda timeout=2.0: None)
    i18n.setup_i18n("en")
    yield
    i18n.setup_i18n("en")
    gettext._translations.clear()
