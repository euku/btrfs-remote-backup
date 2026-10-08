"""Presentation and state management for the onboarding setup wizard.

Qt-free so it can be unit-tested headlessly.  Tracks state across the six pages
of the wizard: Welcome, Choose What, Choose Where, Set Up Access,
Schedule & Retention, and First Backup / Summary.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..core.setup import PRESETS, detect_subvolumes


@dataclass
class WizardState:
    step: int = 0  # 0 to 5
    # Step 1: Choose What
    detected_sources: list[dict[str, object]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    # Step 2: Choose Where
    dest_type: str = "ssh"  # "ssh" or "local"
    dest_host: str = ""
    dest_port: int = 22
    dest_user: str = ""
    dest_path: str = "/mnt/backup-disk/btrfs-remote-backup"

    # Step 3: Access
    ssh_key_path: str = "/var/lib/btrfs-remote-backup/ssh/id_ed25519"
    ssh_pub_key: str = ""
    admin_target: str = ""

    # Step 4: Schedule & Retention
    selected_preset: str = "balanced"
    custom_schedule: str = "hourly"
    custom_keep_snapshots: int = 2
    custom_keep_all_hours: int = 24
    custom_keep_hourly: int = 48
    custom_keep_daily: int = 14
    custom_keep_weekly: int = 8
    custom_keep_monthly: int = 12
    custom_keep_yearly: int = 3

    # Step 5: First Backup / Consent
    perform_first_backup: bool = True


class WizardPresenter:
    """Manages validation and data assembly for the setup wizard."""

    TOTAL_STEPS = 6

    def __init__(self, state: WizardState | None = None) -> None:
        self.state = state or WizardState()
        if not self.state.detected_sources:
            sources, warnings = detect_subvolumes()
            self.state.detected_sources = sources
            self.state.warnings = warnings

    def current_step(self) -> int:
        return self.state.step

    def can_advance(self) -> tuple[bool, str]:
        """Check if the current page has valid inputs to proceed."""
        step = self.state.step
        if step == 0:  # Welcome
            return True, ""
        if step == 1:  # Choose What
            enabled = [s for s in self.state.detected_sources if s.get("enabled")]
            if not enabled:
                return False, "At least one source subvolume must be selected."
            return True, ""
        if step == 2:  # Choose Where
            if not self.state.dest_path:
                return False, "Destination path cannot be empty."
            if self.state.dest_type == "ssh":
                if not self.state.dest_host:
                    return False, "SSH remote host is required."
            return True, ""
        if step == 3:  # Set Up Access
            if self.state.dest_type == "ssh":
                if not self.state.ssh_key_path:
                    return False, "SSH key path is required."
                if not self.state.admin_target:
                    return (
                        False,
                        "An administrator SSH target (user@host) is required "
                        "to install the receiver.",
                    )
            return True, ""
        if step == 4:  # Schedule & Retention
            if self.state.selected_preset not in PRESETS and self.state.selected_preset != "custom":
                return False, "Please select a schedule/retention preset."
            return True, ""
        if step == 5:  # First Backup / Summary
            return True, ""
        return False, "Unknown step"

    def next_step(self) -> bool:
        ok, _msg = self.can_advance()
        if ok and self.state.step < self.TOTAL_STEPS - 1:
            self.state.step += 1
            return True
        return False

    def prev_step(self) -> bool:
        if self.state.step > 0:
            self.state.step -= 1
            return True
        return False

    def build_config_dict(self) -> dict[str, object]:
        """Assemble the complete configuration mapping for TOML serialization."""
        preset_data = PRESETS.get(
            self.state.selected_preset, PRESETS["balanced"]
        )

        sources = [
            {
                "subvolume": str(s["subvolume"]),
                "name": str(s["name"]),
                "enabled": bool(s.get("enabled", True)),
                "exclude": list(s.get("exclude", [])),
            }
            for s in self.state.detected_sources
            if s.get("enabled")
        ]

        dest: dict[str, object] = {
            "type": self.state.dest_type,
            "path": self.state.dest_path,
        }
        if self.state.dest_type == "ssh":
            dest["host"] = self.state.dest_host
            dest["port"] = self.state.dest_port
            if self.state.dest_user:
                dest["user"] = self.state.dest_user
            dest["key"] = self.state.ssh_key_path
            dest["known_hosts"] = "/var/lib/btrfs-remote-backup/ssh/known_hosts"

        retention = preset_data["retention"]
        local_retention = preset_data["local_retention"]
        if self.state.selected_preset == "custom":
            retention = {
                "keep_all_hours": self.state.custom_keep_all_hours,
                "keep_hourly": self.state.custom_keep_hourly,
                "keep_daily": self.state.custom_keep_daily,
                "keep_weekly": self.state.custom_keep_weekly,
                "keep_monthly": self.state.custom_keep_monthly,
                "keep_yearly": self.state.custom_keep_yearly,
            }
            local_retention = {"keep_snapshots": self.state.custom_keep_snapshots}

        return {
            "version": 2,
            "schedule": preset_data["schedule"],
            "sources": sources,
            "destination": dest,
            "retention": retention,
            "local_retention": local_retention,
            "behaviour": {"allow_full_send": "ask", "notify": "errors"},
        }

    def _retention_summary(self) -> str:
        data = self.build_config_dict()
        remote = data["retention"]
        local = data["local_retention"]
        assert isinstance(remote, dict) and isinstance(local, dict)
        return (
            f"all {remote['keep_all_hours']}h; daily {remote['keep_daily']}; "
            f"weekly {remote['keep_weekly']}; monthly {remote['keep_monthly']}; "
            f"yearly {remote['keep_yearly']}; local {local['keep_snapshots']}"
        )

    def summary_rows(self) -> list[tuple[str, str]]:
        """Human-readable summary of the chosen settings."""
        enabled_sources = [
            str(s["name"]) for s in self.state.detected_sources if s.get("enabled")
        ]
        dest_desc = (
            f"SSH: {self.state.dest_user + '@' if self.state.dest_user else ''}"
            f"{self.state.dest_host}:{self.state.dest_path}"
            if self.state.dest_type == "ssh"
            else f"Local: {self.state.dest_path}"
        )
        return [
            ("Sources", ", ".join(enabled_sources) or "None"),
            ("Destination", dest_desc),
            ("Preset", self.state.selected_preset.capitalize()),
            (
                "Initial Retention",
                self._retention_summary(),
            ),
            (
                "Initial Backup",
                "Start immediately" if self.state.perform_first_backup else "Manual start later",
            ),
        ]
