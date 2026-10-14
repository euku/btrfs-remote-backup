"""The installed daemon, configured for one test (S3, S4)."""

from __future__ import annotations

import tomllib
from pathlib import Path

from service_lib import CONFIG, restart_daemon, wait_for_schedule_sync
from systemtest_lib import BackupEnv

TIMER_DROPIN_DIR = Path("/etc/systemd/system/btrfs-remote-backup.timer.d")


def _toml(data: dict) -> str:
    """Render the config with the product's own writer."""
    from btrfs_remote_backup.config import parse_config
    from btrfs_remote_backup.core.setup import config_to_dict, render_config_toml

    return render_config_toml(config_to_dict(parse_config(data)))


class DaemonEnv(BackupEnv):
    """A BackupEnv whose configuration is the daemon's real config file."""

    def write_config(self, **overrides) -> None:
        text = _toml(self.config_dict(**overrides))
        tomllib.loads(text)  # the daemon must be able to read what we wrote
        CONFIG.parent.mkdir(parents=True, exist_ok=True)
        CONFIG.write_text(text)
        CONFIG.chmod(0o640)

    def start(self, **overrides) -> None:
        self.write_config(**overrides)
        restart_daemon()
        wait_for_schedule_sync()
