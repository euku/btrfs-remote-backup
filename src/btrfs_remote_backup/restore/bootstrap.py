"""Bare-metal restore helper (design §7, tier 3).

Intended to be run from a live ISO after a disk failure: it pulls the newest
snapshot of each source out of the destination onto a freshly prepared Btrfs
filesystem.  Deliberately CLI-only and non-magical -- it never touches
partitioning or the bootloader, it just gets the data back and prints the
remaining manual steps.
"""

from __future__ import annotations

import logging
import shlex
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
        """Receive every snapshot into its own ``<target>/<source>`` directory.

        One run names the snapshots of all its sources alike, and ``btrfs
        receive`` names the subvolume after the snapshot, so receiving two
        sources into the same directory fails at the second one.
        """
        if not self.target.is_dir():
            raise RestoreError(
                Translatable("restore target is not a directory: {path}", path=self.target)
            )
        # Checked for every source first: the transfers take hours, so a
        # leftover of an earlier attempt must not surface halfway through.
        for source, name in plan.items:
            received = self.received_path(source, name)
            if received.exists():
                raise RestoreError(
                    Translatable("restore target already exists: {path}", path=received)
                )
        produced: list[Path] = []
        for source, name in plan.items:
            snapshot = self.service.snapshot_path(source, name)
            received = self.received_path(source, name)
            received.parent.mkdir(exist_ok=True)
            send_argv = self.service._remote_send_argv(snapshot)
            receive_argv = ["btrfs", "receive", str(received.parent)]
            log.info("restoring %s/%s -> %s", source, name, received)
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
            produced.append(received)
        return produced

    def received_path(self, source: str, name: str) -> Path:
        return self.target / source / name

    def subvolume_names(self, plan: BootstrapPlan) -> dict[str, str]:
        """The subvolume each source must become, as the restored fstab mounts it.

        The distribution picks those names (``@``, ``@home``, ``root`` …), so
        they are read from the restored ``/etc/fstab``; ``@`` for ``/`` and
        ``@<source>`` otherwise are only the fallback.
        """
        mountpoints = {s.name: str(s.subvolume) for s in self.config.sources}
        mounted: dict[str, str] = {}
        for source, name in plan.items:
            if mountpoints.get(source) == "/":
                mounted = _fstab_subvolumes(self.received_path(source, name) / "etc" / "fstab")
        names: dict[str, str] = {}
        for source, _name in plan.items:
            mountpoint = mountpoints.get(source, "")
            fallback = "@" if mountpoint == "/" else f"@{source}"
            names[source] = mounted.get(mountpoint, fallback)
        return names

    def next_steps(self, plan: BootstrapPlan) -> str:
        """Manual steps the tool intentionally does not perform."""
        names = self.subvolume_names(plan)
        snapshots = "\n".join(
            "     "
            + shlex.join(
                [
                    "btrfs",
                    "subvolume",
                    "snapshot",
                    str(self.received_path(source, name)),
                    str(self.target / names[source]),
                ]
            )
            for source, name in plan.items
        )
        parents = "\n".join(
            f"     {shlex.join(command)}"
            for source, name in plan.items
            for command in self._keep_as_parent(source, name)
        )
        return _(
            "Data restored. Remaining manual steps:\n\n"
            "  1. Received subvolumes are read-only. Make writable copies, named\n"
            "     as /etc/fstab mounts them:\n"
            "{snapshots}\n\n"
            "  2. Mount the copies (subvol=...) and the EFI system partition below\n"
            "     /mnt/root, then update /mnt/root/etc/fstab to the new UUIDs (blkid).\n\n"
            "  3. Keep the received snapshots as parents, or the next backup needs a\n"
            "     full transfer:\n"
            "{parents}\n\n"
            "  4. Reinstall the bootloader:\n"
            "     for d in dev proc sys run; do mount --rbind /$d /mnt/root/$d; done\n"
            "     chroot /mnt/root grub-install    # BIOS boot: append the disk\n"
            "     chroot /mnt/root update-initramfs -u -k all\n"
            "     chroot /mnt/root update-grub\n\n"
            "  5. Reboot and verify before deleting anything on the backup disk."
        ).format(snapshots=snapshots, parents=parents)

    def _keep_as_parent(self, source: str, name: str) -> tuple[list[str], list[str]]:
        """Commands that put a received snapshot where the next backup looks for it.

        A read-only snapshot of a received subvolume keeps its ``received_uuid``.
        """
        directory = Path("/mnt/root", str(self.config.snapshot_base).lstrip("/"), source)
        return (
            ["mkdir", "-p", str(directory)],
            [
                "btrfs",
                "subvolume",
                "snapshot",
                "-r",
                str(self.received_path(source, name)),
                str(directory / name),
            ],
        )


def _fstab_subvolumes(fstab: Path) -> dict[str, str]:
    """Map mount point to btrfs subvolume (relative to the top level) in ``fstab``."""
    try:
        lines = fstab.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}
    result: dict[str, str] = {}
    for line in lines:
        fields = line.split()
        if len(fields) < 4 or fields[0].startswith("#") or fields[2] != "btrfs":
            continue
        for option in fields[3].split(","):
            key, _sep, value = option.partition("=")
            value = value.strip("/")
            # fstab comes out of the backup: only plain relative names.
            if key == "subvol" and value and ".." not in value.split("/"):
                result[fields[1]] = value
    return result
