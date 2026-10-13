"""Bytes the backup actually writes to a local destination disk.

The transfer counter measures the send stream as ``btrfs receive`` takes it.
On a local disk that figure is misleading: receive writes into the page
cache, so the stream races ahead until the kernel's dirty limit is reached
and then stalls (speed 0) while a slow disk -- typically a USB drive -- drains
the cache.  The user sees bursts and zeros although the disk writes at a
steady rate.

This module reads what reaches the disk instead, without any subprocess:

* preferably ``wbytes`` from ``io.stat`` of the process's own cgroup (v2).
  With cgroup writeback the kernel charges written-back pages to the cgroup
  that dirtied them, so this is what the daemon and its ``btrfs receive``
  wrote, even when the writeback runs in kernel threads;
* otherwise the sectors written of the filesystem's block devices
  (``/sys/class/block/<dev>/stat``), which also includes other writers.  A
  dedicated backup disk has few, so this is a usable fallback, e.g. for
  ``--oneshot`` outside the service or without the io controller.

Btrfs reports anonymous device numbers (``st_dev`` is ``0:xx``), so the
devices are found through ``/proc/self/mountinfo`` and ``/sys/fs/btrfs``,
which also covers filesystems spanning several devices.  Everything is read
below an injectable ``root`` so the tests can build fake trees.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

SECTOR_BYTES = 512
_OCTAL_ESCAPE = re.compile(r"\\([0-7]{3})")


@dataclass(frozen=True)
class BlockDevice:
    """One block device of the destination filesystem."""

    #: Kernel name, e.g. ``sda1`` or ``dm-0``.
    name: str
    #: ``MAJ:MIN`` of the device that cgroup I/O statistics are kept for: the
    #: whole disk for a partition, the device itself otherwise (dm/LUKS, md).
    disk: str


def _unescape(field: str) -> str:
    """Undo mountinfo's octal escapes (``\\040`` for a space, …)."""
    return _OCTAL_ESCAPE.sub(lambda m: chr(int(m.group(1), 8)), field)


def find_mount(path: Path, *, root: Path = Path("/")) -> tuple[str, str] | None:
    """``(fstype, source)`` of the mount that contains ``path``.

    The longest mount point that is a prefix of ``path`` wins; later lines
    win ties, because a later mount on the same point hides the earlier one.
    """
    try:
        lines = (root / "proc/self/mountinfo").read_text().splitlines()
    except OSError:
        return None
    target = os.path.normpath(str(path))
    best: tuple[int, str, str] | None = None
    for line in lines:
        head, sep, tail = line.partition(" - ")
        fields = head.split()
        rest = tail.split()
        if not sep or len(fields) < 5 or len(rest) < 2:
            continue
        mount_point = _unescape(fields[4])
        inside = target == mount_point or target.startswith(mount_point.rstrip("/") + "/")
        if inside and (best is None or len(mount_point) >= best[0]):
            best = (len(mount_point), rest[0], _unescape(rest[1]))
    return (best[1], best[2]) if best else None


def _device_name(source: str, root: Path) -> str | None:
    """Kernel name of a mount source; ``/dev/mapper/x`` resolves to ``dm-N``."""
    if not source.startswith("/dev/"):
        return None
    resolved = Path(os.path.realpath(root / source.lstrip("/")))
    return resolved.name


def _block_device(name: str, root: Path) -> BlockDevice | None:
    node = root / "sys/class/block" / name
    try:
        real = Path(os.path.realpath(node))
        # A partition shares the request queue, and therefore the cgroup
        # statistics, of its disk.  dm devices have their own: stay on them.
        owner = real.parent if (real / "partition").exists() else real
        return BlockDevice(name=name, disk=(owner / "dev").read_text().strip())
    except OSError:
        return None


def filesystem_devices(path: Path, *, root: Path = Path("/")) -> list[BlockDevice]:
    """Every block device of the filesystem mounted at or above ``path``."""
    mount = find_mount(path, root=root)
    if mount is None:
        return []
    fstype, source = mount
    name = _device_name(source, root)
    if name is None:
        return []
    names = [name]
    if fstype == "btrfs":
        # A multi-device btrfs is mounted from one of its devices; the
        # filesystem's sysfs directory lists all of them.
        for fs_dir in sorted((root / "sys/fs/btrfs").glob("*/devices")):
            members = sorted(entry.name for entry in fs_dir.iterdir())
            if name in members:
                names = members
                break
    devices = [_block_device(n, root) for n in names]
    return [d for d in devices if d is not None]


def _cgroup_io_stat(root: Path) -> Path | None:
    """``io.stat`` of this process's cgroup v2, if the io controller is on."""
    try:
        lines = (root / "proc/self/cgroup").read_text().splitlines()
    except OSError:
        return None
    for line in lines:
        if line.startswith("0::"):
            relative = line[3:].strip().lstrip("/")
            if not relative:
                return None  # the root cgroup has no io.stat
            candidate = root / "sys/fs/cgroup" / relative / "io.stat"
            return candidate if os.access(candidate, os.R_OK) else None
    return None


def parse_io_stat(text: str, disks: set[str]) -> int:
    """Sum of ``wbytes`` over ``disks`` (``MAJ:MIN``) in a cgroup ``io.stat``.

    A device the cgroup has not written to yet has no line, which means 0.
    """
    total = 0
    for line in text.splitlines():
        key, _, rest = line.partition(" ")
        if key not in disks:
            continue
        for item in rest.split():
            name, _, value = item.partition("=")
            if name == "wbytes" and value.isdigit():
                total += int(value)
    return total


def parse_block_stat(text: str) -> int:
    """Bytes written according to a ``/sys/class/block/<dev>/stat`` line."""
    fields = text.split()
    # Field 7 is "sectors written", always in 512-byte units.
    return int(fields[6]) * SECTOR_BYTES if len(fields) > 6 else 0


class WriteMeter:
    """Bytes written to the destination's devices since the meter was opened.

    :meth:`written` is cheap (one small sysfs read) and safe to call from any
    thread.  A read error keeps the last value instead of failing a backup
    over a statistic.
    """

    def __init__(
        self, devices: list[BlockDevice], io_stat: Path | None, *, root: Path = Path("/")
    ) -> None:
        self.devices = devices
        self.io_stat = io_stat
        self.root = root
        #: ``"cgroup"`` (this process tree only) or ``"device"`` (all writers).
        self.source = "cgroup" if io_stat is not None else "device"
        self._disks = {d.disk for d in devices}
        self._baseline = self._read()
        self._last = 0

    def _read(self) -> int:
        if self.io_stat is not None:
            return parse_io_stat(self.io_stat.read_text(), self._disks)
        return sum(
            parse_block_stat((self.root / "sys/class/block" / d.name / "stat").read_text())
            for d in self.devices
        )

    def written(self) -> int:
        try:
            self._last = max(self._read() - self._baseline, self._last)
        except (OSError, ValueError):
            pass
        return self._last


def open_write_meter(path: Path, *, root: Path = Path("/")) -> WriteMeter | None:
    """A :class:`WriteMeter` for the disk holding ``path``, or None.

    None means the devices could not be determined; callers then show only
    the stream rate.  Never raises.
    """
    try:
        devices = filesystem_devices(path, root=root)
        if not devices:
            log.debug("no block device found for %s; disk write rate unavailable", path)
            return None
        meter = WriteMeter(devices, _cgroup_io_stat(root), root=root)
    except (OSError, ValueError) as exc:
        log.debug("cannot measure disk writes for %s: %s", path, exc)
        return None
    # INFO: the journal is the only place showing which source the hardened
    # daemon unit actually got.
    log.info(
        "measuring disk writes for %s on %s via %s",
        path,
        ", ".join(f"{d.name} ({d.disk})" for d in meter.devices),
        meter.source,
    )
    return meter
