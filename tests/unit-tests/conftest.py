"""Shared test fixtures.

A :class:`FakeRunner` stands in for real subprocess execution so the whole
backup flow can be exercised without root, btrfs or a network.
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass, field

import pytest

from btrfs_remote_backup.core.runner import CompletedCommand


@dataclass
class FakeRunner:
    """Records commands and replays scripted responses."""

    dry_run: bool = False
    responses: dict[str, CompletedCommand] = field(default_factory=dict)
    default: CompletedCommand | None = None
    calls: list[list[str]] = field(default_factory=list)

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

    def rendered_calls(self) -> list[str]:
        return [shlex.join(call) for call in self.calls]

    def called_with(self, fragment: str) -> bool:
        return any(fragment in call for call in self.rendered_calls())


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
    # Test runs must never write to the developer's real journal.
    monkeypatch.setenv("BTRFS_REMOTE_BACKUP_NO_JOURNAL", "1")
    return home
