"""Presentation and state management for the onboarding setup wizard.

Qt-free so it can be unit-tested headlessly.  Tracks state across the six pages
of the wizard: Welcome, Choose What, Choose Where, Set Up Access,
Schedule & Retention, and First Backup / Summary.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..core.setup import PRESETS, detect_subvolumes, get_remote_setup_one_liner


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
    ssh_key_path: str = "/var/lib/btrfs-remote-backup/id_ed25519"
    ssh_pub_key: str = ""
    remote_helper_path: str = "/usr/local/sbin/btrfs-remote-backup-helper"

    # Step 4: Schedule & Retention
    selected_preset: str = "balanced"
    custom_schedule: str = "hourly"
    custom_keep_snapshots: int = 2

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
            if self.state.dest_type == "ssh" and not self.state.ssh_key_path:
                return False, "SSH key path is required."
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

    def get_one_liner(self) -> str:
        pub = self.state.ssh_pub_key or "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA..."
        return get_remote_setup_one_liner(
            pub, self.state.dest_path, self.state.remote_helper_path
        )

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
            dest["helper"] = self.state.remote_helper_path

        return {
            "version": 1,
            "schedule": preset_data["schedule"],
            "sources": sources,
            "destination": dest,
            "retention": preset_data["retention"],
            "local_retention": preset_data["local_retention"],
            "behaviour": {"allow_full_send": "ask", "notify": "errors"},
        }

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
                "Initial Backup",
                "Start immediately" if self.state.perform_first_backup else "Manual start later",
            ),
        ]
