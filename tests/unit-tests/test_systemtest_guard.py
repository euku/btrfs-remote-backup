"""The system tests refuse to run outside their disposable VM.

They run as root against loop devices, mounts, sshd and systemd; on a
workstation or a CI runner they would modify the host.  The guard in
tests/systemtests/conftest.py must stop them before any test module is
imported, with a loud error rather than a skip.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def test_system_tests_refuse_to_run_on_the_host(tmp_path):
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTEST_")}
    result = subprocess.run(
        [
            sys.executable, "-m", "pytest", "-p", "no:cacheprovider",
            "--rootdir", str(REPO), "-c", str(REPO / "pyproject.toml"),
            "--basetemp", str(tmp_path / "basetemp"),
            str(REPO / "tests" / "systemtests"),
        ],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 4, output
    assert "refusing to run system tests here" in output
    assert "run-vm.sh" in output
    # Refused before collection: no test ran, none was even imported.
    assert "passed" not in output and "collected" not in output
