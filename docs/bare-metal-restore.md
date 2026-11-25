# Bare-Metal Restore Guide

This guide describes how to restore a complete system from `btrfs-remote-backup`
onto a new or erased machine using a live ISO.

Partitioning, the bootloader and `/etc/fstab` are yours to handle;
`btrfs-remote-backup` only gets the data back. The EFI system partition, swap,
other operating systems and nested subvolumes are not part of the backup.

## 1. Boot a live ISO

Use a live system close to the backed-up distribution, in UEFI mode if the
machine boots by UEFI (`ls /sys/firmware/efi`). Work as root.

## 2. Prepare and mount the target filesystem

Identify the target drive with `lsblk`, partition it, and create the file
systems. **This erases the drive.** Reusing the old UUIDs (`mkfs.btrfs -U`,
`mkswap -U`, `mkfs.vfat -i`) keeps `/etc/fstab` and the GRUB configuration
valid; never do that while the old disk is attached.

```bash
mkfs.btrfs -L sysroot /dev/nvme0n1p3
mkdir -p /mnt/target
mount /dev/nvme0n1p3 /mnt/target
```

## 3. Get the data back

### With btrfs-remote-backup

This needs the configuration file and, for an SSH destination, the SSH key and
`known_hosts` file it names. Keep copies of them off the machine.

```bash
btrfs-remote-backup bootstrap /mnt/target --dry-run   # preview
btrfs-remote-backup bootstrap /mnt/target
```

The newest snapshot of every source is received, read-only, as
`/mnt/target/<source>/<snapshot>`. Each source gets its own directory because
the snapshots of one run share a name. The command then prints the remaining
steps with the subvolume names that the restored `/etc/fstab` expects.

### Without it, from an attached backup disk

```bash
mount -o ro,subvolid=5 /dev/sdX1 /mnt/backup
mkdir -p /mnt/target/root /mnt/target/home
set -o pipefail
btrfs send /mnt/backup/<path>/root/<snapshot> | btrfs receive /mnt/target/root
btrfs send /mnt/backup/<path>/home/<snapshot> | btrfs receive /mnt/target/home
```

## 4. Create writable subvolumes

Use the names in the `subvol=` options of the restored `/etc/fstab`; `@` and
`@home` are examples.

```bash
btrfs subvolume snapshot /mnt/target/root/<snapshot> /mnt/target/@
btrfs subvolume snapshot /mnt/target/home/<snapshot> /mnt/target/@home
```

## 5. Mount the restored system

```bash
mkdir -p /mnt/root
mount -o subvol=@ /dev/nvme0n1p3 /mnt/root
mount -o subvol=@home /dev/nvme0n1p3 /mnt/root/home
mount /dev/nvme0n1p1 /mnt/root/boot/efi
for d in dev proc sys run; do
    mount --rbind /$d /mnt/root/$d
    mount --make-rslave /mnt/root/$d
done
```

Compare `/mnt/root/etc/fstab` with `blkid` and correct the UUIDs if they differ.

## 6. Keep the received snapshots as parents

Copy them into the snapshot directory (`paths.snapshot_base` in the
configuration, `<snapshot_base>` below) of the restored system. Without this the
next backup finds no common snapshot and needs a full transfer (`--full`).

```bash
mkdir -p /mnt/root<snapshot_base>/root /mnt/root<snapshot_base>/home
btrfs subvolume snapshot -r /mnt/target/root/<snapshot> /mnt/root<snapshot_base>/root/<snapshot>
btrfs subvolume snapshot -r /mnt/target/home/<snapshot> /mnt/root<snapshot_base>/home/<snapshot>
```

The snapshot must keep its name and stay read-only, and the destination must
still hold the original. If `<snapshot_base>` is a mount of its own, mount it
first.

## 7. Reinstall the bootloader

For Debian and Ubuntu with GRUB on UEFI; other distributions name the commands
differently. `<id>` is the name of the directory below `EFI/`.

```bash
chroot /mnt/root
grub-install --target=x86_64-efi --efi-directory=/boot/efi --bootloader-id=<id>
update-initramfs -u -k all
update-grub
exit
umount -R /mnt/root
```

Reboot and verify the system before deleting anything on the backup disk.
