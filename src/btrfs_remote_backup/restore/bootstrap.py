"""Bare-metal restore helper (design §7, tier 3).

Intended to be run from a live ISO after a disk failure: it pulls the newest
snapshot of each source out of the destination onto a freshly prepared Btrfs
filesystem.  Deliberately CLI-only and non-magical -- it never touches
partitioning or the bootloader, it just gets the data back and prints the
remaining manual steps.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from ..config import Config
from ..core.runner import Runner
from ..core.transfer import run_pipeline
from ..i18n import Translatable, _
from .service import RestoreError, RestoreService

log = logging.getLogger(__name__)


@dataclass
class BootstrapPlan:
    """What a bootstrap would do, so it can be shown before it runs."""

    target: Path
    items: tuple[tuple[str, str], ...]  # (source, snapshot name)

    def describe(self) -> str:
        lines = [_("Restore target: {path}").format(path=self.target), ""]
        for source, name in self.items:
            lines.append(f"  {source:<12} <- {name}")
        return "\n".join(lines)


class BootstrapRestore:
    """Restores the newest snapshot of every source onto a mounted filesystem."""

    def __init__(
        self, config: Config, target: Path, runner: Runner | None = None
    ) -> None:
        self.config = config
        self.target = target
        self.runner = runner or Runner()
        self.service = RestoreService(config, self.runner)

    def plan(self, sources: list[str] | None = None) -> BootstrapPlan:
        names = sources or [s.name for s in self.config.sources]
        items: list[tuple[str, str]] = []
        for name in names:
            snapshots = self.service.list_snapshots(name)
            if not snapshots:
                raise RestoreError(
                    Translatable("no snapshots available for source {name}", name=repr(name))
                )
            items.append((name, snapshots[0].name))
        return BootstrapPlan(target=self.target, items=tuple(items))

    def execute(self, plan: BootstrapPlan) -> list[Path]:
        if not self.target.is_dir():
            raise RestoreError(
                Translatable("restore target is not a directory: {path}", path=self.target)
            )
        produced: list[Path] = []
        for source, name in plan.items:
            snapshot = self.service.snapshot_path(source, name)
            send_argv = self.service._remote_send_argv(snapshot)
            receive_argv = ["btrfs", "receive", str(self.target)]
            log.info("restoring %s/%s -> %s", source, name, self.target)
            result = run_pipeline([send_argv, receive_argv], self.runner)
            if not result.ok:
                detail = result.receive_stderr or result.send_stderr
                raise RestoreError(
                    Translatable(
                        "restoring {source}/{name} failed: {detail}",
                        source=source,
                        name=name,
                        detail=detail,
                    )
                )
            produced.append(self.target / name)
        return produced

    def next_steps(self, plan: BootstrapPlan) -> str:
        """Manual steps the tool intentionally does not perform."""
        renames = "\n".join(
            f"     mv {self.target}/{name} {self.target}/@{source}"
            for source, name in plan.items
        )
        return _(
            "Data restored. Remaining manual steps:\n\n"
            "  1. Received subvolumes are read-only. Make writable copies:\n"
            "{renames}\n"
            "     btrfs subvolume snapshot <ro-subvol> <writable-name>\n\n"
            "  2. Update /etc/fstab on the restored root to match the new UUIDs\n"
            "     (blkid) and subvolume names.\n\n"
            "  3. Reinstall the bootloader, e.g. with the restored root mounted:\n"
            "     for d in dev proc sys run; do mount --rbind /$d /mnt/root/$d; done\n"
            "     chroot /mnt/root grub-install /dev/sdX\n"
            "     chroot /mnt/root update-grub\n\n"
            "  4. Reboot and verify before deleting anything on the backup disk."
        ).format(renames=renames)
