"""Disk write meter: device discovery and counters over fake /proc and /sys trees."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from btrfs_remote_backup.config import Destination
from btrfs_remote_backup.core import remote
from btrfs_remote_backup.core.diskio import (
    BlockDevice,
    filesystem_devices,
    find_mount,
    open_write_meter,
    parse_block_stat,
    parse_io_stat,
)
from btrfs_remote_backup.core.runner import Runner

CGROUP = "system.slice/btrfs-remote-backup-daemon.service"


class Tree:
    """A minimal /proc, /sys and /dev layout below ``root``."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.mounts: list[str] = []
        (root / "proc/self").mkdir(parents=True)
        (root / "sys/class/block").mkdir(parents=True)
        (root / "dev").mkdir()
        self.write_mounts()

    def write_mounts(self) -> None:
        (self.root / "proc/self/mountinfo").write_text("".join(self.mounts))

    def mount(self, mount_point: str, source: str, fstype: str = "btrfs") -> None:
        escaped = mount_point.replace(" ", "\\040")
        n = len(self.mounts) + 20
        self.mounts.append(
            f"{n} 1 0:{n} / {escaped} rw,relatime shared:{n} - {fstype} {source} rw\n"
        )
        self.write_mounts()

    def _node(self, sys_dir: Path, name: str, majmin: str, sectors: int) -> None:
        sys_dir.mkdir(parents=True, exist_ok=True)
        (sys_dir / "dev").write_text(majmin + "\n")
        self.set_sectors(sys_dir, sectors)
        link = self.root / "sys/class/block" / name
        link.symlink_to(os.path.relpath(sys_dir, link.parent))
        (self.root / "dev" / name).touch()

    @staticmethod
    def set_sectors(sys_dir: Path, sectors: int) -> None:
        (sys_dir / "stat").write_text(f"  100 0 800 50 200 0 {sectors} 70 0 90 120 0 0 0 0\n")

    def disk(self, name: str, majmin: str, partitions: dict[str, str]) -> Path:
        disk_dir = self.root / "sys/devices/pci0/block" / name
        self._node(disk_dir, name, majmin, 0)
        for part, part_majmin in partitions.items():
            self._node(disk_dir / part, part, part_majmin, 0)
            (disk_dir / part / "partition").write_text("1\n")
        return disk_dir

    def dm(self, name: str, majmin: str, mapper: str) -> Path:
        dm_dir = self.root / "sys/devices/virtual/block" / name
        self._node(dm_dir, name, majmin, 0)
        (self.root / "dev/mapper").mkdir(exist_ok=True)
        (self.root / "dev/mapper" / mapper).symlink_to(f"../{name}")
        return dm_dir

    def btrfs(self, fsid: str, *names: str) -> None:
        devices = self.root / "sys/fs/btrfs" / fsid / "devices"
        devices.mkdir(parents=True)
        for name in names:
            (devices / name).symlink_to(self.root / "sys/class/block" / name)

    def cgroup(self, io_stat: str | None, path: str = CGROUP) -> Path:
        (self.root / "proc/self/cgroup").write_text(f"0::/{path}\n")
        directory = self.root / "sys/fs/cgroup" / path
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / "io.stat"
        if io_stat is not None:
            target.write_text(io_stat)
        return target


@pytest.fixture
def tree(tmp_path) -> Tree:
    return Tree(tmp_path / "root")


# ---- device discovery ------------------------------------------------------


def test_partition_is_accounted_on_its_whole_disk(tree):
    tree.disk("sda", "8:0", {"sda1": "8:1"})
    tree.btrfs("fs-1", "sda1")
    tree.mount("/", "/dev/nvme0n1p2")
    tree.mount("/media/user/backup disk", "/dev/sda1")
    devices = filesystem_devices(Path("/media/user/backup disk/host"), root=tree.root)
    # cgroup io.stat keys by disk (8:0), not partition (8:1).
    assert devices == [BlockDevice(name="sda1", disk="8:0")]


def test_longest_mount_prefix_wins_and_siblings_do_not_match(tree):
    tree.mount("/", "/dev/nvme0n1p2")
    tree.mount("/media", "/dev/sdb1", "ext4")
    tree.mount("/media/backup", "/dev/sda1")
    assert find_mount(Path("/media/backup/x"), root=tree.root) == ("btrfs", "/dev/sda1")
    # "/media/backup2" is not inside "/media/backup".
    assert find_mount(Path("/media/backup2"), root=tree.root) == ("ext4", "/dev/sdb1")


def test_luks_mapper_device_stays_on_the_dm_device(tree):
    tree.disk("sda", "8:0", {"sda1": "8:1"})
    tree.dm("dm-0", "253:0", "luks-abc")
    tree.btrfs("fs-1", "dm-0")
    tree.mount("/mnt/backup", "/dev/mapper/luks-abc")
    devices = filesystem_devices(Path("/mnt/backup"), root=tree.root)
    assert devices == [BlockDevice(name="dm-0", disk="253:0")]


def test_multi_device_btrfs_lists_every_member(tree):
    tree.disk("sda", "8:0", {"sda1": "8:1"})
    tree.disk("sdb", "8:16", {"sdb1": "8:17"})
    tree.btrfs("fs-other", "nvme0n1p2")
    tree.btrfs("fs-1", "sda1", "sdb1")
    tree.mount("/mnt/backup", "/dev/sdb1")
    devices = filesystem_devices(Path("/mnt/backup"), root=tree.root)
    assert {d.disk for d in devices} == {"8:0", "8:16"}


def test_non_device_mount_has_no_meter(tree):
    tree.mount("/", "tmpfs", "tmpfs")
    assert filesystem_devices(Path("/x"), root=tree.root) == []
    assert open_write_meter(Path("/x"), root=tree.root) is None


def test_missing_mountinfo_has_no_meter(tmp_path):
    assert open_write_meter(Path("/mnt"), root=tmp_path) is None


# ---- counters ---------------------------------------------------------------


def test_parse_io_stat_sums_write_bytes_of_the_given_disks_only():
    text = (
        "8:0 rbytes=10 wbytes=4096 rios=1 wios=2 dbytes=0 dios=0\n"
        "8:16 rbytes=0 wbytes=1000 rios=0 wios=1 dbytes=0 dios=0\n"
        "259:0 rbytes=999999 wbytes=777 rios=9 wios=1 dbytes=0 dios=0\n"
    )
    assert parse_io_stat(text, {"8:0", "8:16"}) == 5096
    assert parse_io_stat(text, {"253:0"}) == 0


def test_parse_block_stat_reads_sectors_written():
    assert parse_block_stat("1 0 8 1 2 0 16 1 0 1 2 0 0 0 0") == 16 * 512
    assert parse_block_stat("") == 0


def test_cgroup_meter_counts_from_zero_and_ignores_other_disks(tree):
    disk_dir = tree.disk("sda", "8:0", {"sda1": "8:1"})
    tree.btrfs("fs-1", "sda1")
    tree.mount("/media/backup", "/dev/sda1")
    # No line for 8:0 yet: the daemon has not written to the disk.
    io_stat = tree.cgroup("259:0 rbytes=5000 wbytes=100 rios=1 wios=1 dbytes=0 dios=0\n")
    meter = open_write_meter(Path("/media/backup"), root=tree.root)
    assert meter is not None and meter.source == "cgroup"
    assert meter.written() == 0

    io_stat.write_text(
        "8:0 rbytes=0 wbytes=3000000 rios=0 wios=9 dbytes=0 dios=0\n"
        "259:0 rbytes=9000000 wbytes=100 rios=1 wios=1 dbytes=0 dios=0\n"
    )
    # Other processes writing the disk do not count with the cgroup source.
    Tree.set_sectors(disk_dir / "sda1", 999_999)
    assert meter.written() == 3_000_000


def test_meter_falls_back_to_device_sectors_without_io_controller(tree):
    disk_dir = tree.disk("sda", "8:0", {"sda1": "8:1"})
    tree.btrfs("fs-1", "sda1")
    tree.mount("/media/backup", "/dev/sda1")
    tree.cgroup(None)  # cgroup exists, io controller not enabled
    Tree.set_sectors(disk_dir / "sda1", 1000)
    meter = open_write_meter(Path("/media/backup"), root=tree.root)
    assert meter is not None and meter.source == "device"
    assert meter.written() == 0
    Tree.set_sectors(disk_dir / "sda1", 3000)
    assert meter.written() == 2000 * 512


def test_root_cgroup_uses_the_device_fallback(tree):
    tree.disk("sda", "8:0", {"sda1": "8:1"})
    tree.btrfs("fs-1", "sda1")
    tree.mount("/media/backup", "/dev/sda1")
    (tree.root / "proc/self/cgroup").write_text("0::/\n")
    meter = open_write_meter(Path("/media/backup"), root=tree.root)
    assert meter is not None and meter.source == "device"


def test_device_fallback_sums_every_member_of_the_filesystem(tree):
    sda = tree.disk("sda", "8:0", {"sda1": "8:1"})
    sdb = tree.disk("sdb", "8:16", {"sdb1": "8:17"})
    tree.btrfs("fs-1", "sda1", "sdb1")
    tree.mount("/mnt/backup", "/dev/sda1")
    meter = open_write_meter(Path("/mnt/backup"), root=tree.root)
    assert meter is not None
    Tree.set_sectors(sda / "sda1", 10)
    Tree.set_sectors(sdb / "sdb1", 30)
    assert meter.written() == 40 * 512


def test_read_errors_keep_the_last_value_and_never_go_backwards(tree):
    tree.disk("sda", "8:0", {"sda1": "8:1"})
    tree.btrfs("fs-1", "sda1")
    tree.mount("/media/backup", "/dev/sda1")
    io_stat = tree.cgroup("8:0 wbytes=1000\n")
    meter = open_write_meter(Path("/media/backup"), root=tree.root)
    assert meter is not None
    io_stat.write_text("8:0 wbytes=5000\n")
    assert meter.written() == 4000
    io_stat.unlink()  # disk unplugged, cgroup gone, …
    assert meter.written() == 4000
    io_stat.write_text("8:0 wbytes=10\n")  # counter reset
    assert meter.written() == 4000


def test_unplugged_disk_keeps_the_device_meter_alive(tree):
    disk_dir = tree.disk("sda", "8:0", {"sda1": "8:1"})
    tree.btrfs("fs-1", "sda1")
    tree.mount("/media/backup", "/dev/sda1")
    meter = open_write_meter(Path("/media/backup"), root=tree.root)
    assert meter is not None
    Tree.set_sectors(disk_dir / "sda1", 8)
    assert meter.written() == 4096
    (disk_dir / "sda1" / "stat").unlink()
    assert meter.written() == 4096


# ---- destinations -----------------------------------------------------------


def test_only_a_real_local_destination_opens_a_meter(monkeypatch, tmp_path):
    opened: list[Path] = []
    monkeypatch.setattr(
        remote, "open_write_meter", lambda path: opened.append(path) or "meter"
    )
    local = Destination(type="local", path=tmp_path / "dest")
    assert remote.LocalDestination(local, Runner()).write_meter() == "meter"
    assert opened == [(tmp_path / "dest").resolve()]
    assert remote.LocalDestination(local, Runner(dry_run=True)).write_meter() is None

    ssh = Destination(type="ssh", host="backup.example", path=Path("/srv/backup"))
    assert remote.SshDestination(ssh, Runner()).write_meter() is None
    assert len(opened) == 1

