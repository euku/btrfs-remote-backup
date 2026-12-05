#!/bin/bash
# Smoke test for the installed .deb/.rpm packages (both the base and the gui
# package), run by .github/workflows/packages.yml inside a container of the
# target distribution. It checks that every file lands where the services,
# D-Bus, polkit and Plasma look for it, not that a backup works: the system
# tests cover that.

set -euo pipefail

fail=0
check() {
    if "$@"; then
        echo "ok    $*"
    else
        echo "FAIL  $*"
        fail=1
    fi
}

for bin in btrfs-remote-backup btrfs-remote-backup-daemon btrfs-remote-backup-tray; do
    check test -x "/usr/bin/$bin"
done
check btrfs-remote-backup --help >/dev/null
check btrfs-remote-backup-daemon --help >/dev/null

# The module must sit in the distribution's own Python path, not below
# /usr/local or a versioned path of the build host.
module=$(python3 -c 'import btrfs_remote_backup; print(btrfs_remote_backup.__file__)')
echo "module: $module"
check test "${module#/usr/local}" = "$module"
check python3 -c 'import btrfs_remote_backup.daemon.dbus_service'
check python3 -c 'import btrfs_remote_backup.gui.tray, PyQt6.QtWidgets'

for unit in /usr/lib/systemd/system/btrfs-remote-backup-daemon.service \
            /usr/lib/systemd/system/btrfs-remote-backup.service; do
    check test -f "$unit"
    exe=$(sed -n 's/^ExecStart=\([^ ]*\).*/\1/p' "$unit")
    check test -x "$exe"
done
check test -f /usr/lib/systemd/system/btrfs-remote-backup.timer
check test -f /usr/lib/tmpfiles.d/btrfs-remote-backup.conf
check test -f /usr/share/dbus-1/system.d/io.github.euku.BtrfsRemoteBackup1.conf
check test -f /usr/share/polkit-1/actions/io.github.euku.btrfsremotebackup.policy
check test -f /usr/share/btrfs-remote-backup/config.example.toml
check test -f /usr/share/btrfs-remote-backup/setup-remote.sh
check test -f /usr/share/btrfs-remote-backup/btrfs-remote-backup-helper
check test -f /usr/share/locale/de/LC_MESSAGES/btrfs-remote-backup.mo
check test -f /usr/share/applications/io.github.euku.BtrfsRemoteBackup.desktop
check test -f /etc/xdg/autostart/io.github.euku.BtrfsRemoteBackup.desktop
check test -f /usr/share/knotifications6/btrfs-remote-backup.notifyrc
check test -f /usr/share/kio/servicemenus/btrfs-remote-backup-restore.desktop
check test -f /usr/share/plasma/plasmoids/io.github.euku.btrfsremotebackup/metadata.json
check test -f /usr/share/plasma/plasmoids/io.github.euku.btrfsremotebackup/contents/ui/main.qml

# The unit's ReadWritePaths= need these; the packages create them through
# tmpfiles.d when systemd-tmpfiles is installed.
if command -v systemd-tmpfiles >/dev/null; then
    for dir in /etc/btrfs-remote-backup \
               /etc/systemd/system/btrfs-remote-backup.timer.d \
               /var/lib/btrfs-remote-backup; do
        check test -d "$dir"
    done
fi

# Installation must not enable anything.
check test ! -e /etc/systemd/system/multi-user.target.wants/btrfs-remote-backup-daemon.service
check test ! -e /etc/systemd/system/timers.target.wants/btrfs-remote-backup.timer

exit "$fail"
