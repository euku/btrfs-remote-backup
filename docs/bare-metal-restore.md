# Bare-Metal Restore Guide

This guide describes how to restore a complete system from `btrfs-remote-backup` onto a new or erased machine using a live ISO.

## Overview

Bare-metal restore pulls snapshots from your remote (or local) backup destination and reconstitutes your root and home subvolumes on a fresh Btrfs filesystem.

## Step-by-Step Procedure

### 1. Boot a Live ISO
Boot the target system using any modern Linux live ISO (e.g., Fedora, Arch Linux, or KDE Neon). Ensure network connectivity and SSH access to your backup server.

### 2. Format and Mount the Target Filesystem
Identify the target drive (e.g. `/dev/nvme0n1p2`) and format as Btrfs if needed:

```bash
mkfs.btrfs -f -L "sysroot" /dev/nvme0n1p2
mkdir -p /mnt/target
mount /dev/nvme0n1p2 /mnt/target
```

### 3. Run Bootstrap Restore
Install or unpack `btrfs-remote-backup` on the live environment and run the `bootstrap` command:

```bash
btrfs-remote-backup bootstrap /mnt/target
```

You can pass `--dry-run` to preview the subvolumes that will be received:

```bash
btrfs-remote-backup bootstrap /mnt/target --dry-run
```

The bootstrap command will:
1. Connect to the configured remote backup host using your SSH key.
2. Identify the latest snapshots for all enabled subvolumes (e.g. `root`, `home`).
3. Receive them into `/mnt/target/<source>-bootstrap-<timestamp>`.
4. Create writable snapshots of received subvolumes at `/mnt/target/<source>`.

### 4. Update Bootloader and System Config
After the restore completes:
1. Chroot into the restored system:
   ```bash
   mount --bind /dev /mnt/target/root/dev
   mount --bind /proc /mnt/target/root/proc
   mount --bind /sys /mnt/target/root/sys
   chroot /mnt/target/root
   ```
2. Update `/etc/fstab` UUIDs to match the new filesystem (`blkid`).
3. Reinstall GRUB / systemd-boot:
   ```bash
   grub-install /dev/nvme0n1
   update-grub
   ```
4. Exit chroot and reboot into your restored system!
