#!/bin/bash
# Install btrfs-remote-backup (daemon + tray applet) system-wide.
#
#   sudo ./install.sh
#
# Uninstall with: sudo ./install.sh --uninstall

set -euo pipefail

PREFIX="${PREFIX:-/usr}"
SYSCONFDIR="${SYSCONFDIR:-/etc}"
STATEDIR="/var/lib/btrfs-remote-backup"

die() { echo "error: $*" >&2; exit 1; }
[[ $EUID -eq 0 ]] || die "run as root"

# Earlier development versions used the org.btrfs.* namespace, which belongs
# to the Btrfs project.  Remove what they installed so an upgrade does not leave a
# second autostart entry, a stale D-Bus policy or polkit actions behind.
remove_legacy_names() {
    rm -f "$SYSCONFDIR"/dbus-1/system.d/org.btrfs.RemoteBackup1.conf
    rm -f "$PREFIX"/share/polkit-1/actions/org.btrfs.remotebackup.policy
    rm -f "$PREFIX"/share/applications/org.btrfs.RemoteBackup.desktop
    rm -f "$SYSCONFDIR"/xdg/autostart/org.btrfs.RemoteBackup.desktop
    rm -rf "$PREFIX"/share/plasma/plasmoids/org.btrfs.remotebackup
}

if [[ "${1:-}" == "--uninstall" ]]; then
    remove_legacy_names
    systemctl disable --now btrfs-remote-backup.timer 2>/dev/null || true
    systemctl disable --now btrfs-remote-backup-daemon.service 2>/dev/null || true
    rm -f "$SYSCONFDIR"/systemd/system/btrfs-remote-backup{,-daemon}.{service,timer}
    rm -rf "$SYSCONFDIR"/systemd/system/btrfs-remote-backup.timer.d
    rm -f "$SYSCONFDIR"/dbus-1/system.d/io.github.euku.BtrfsRemoteBackup1.conf
    rm -f "$PREFIX"/share/polkit-1/actions/io.github.euku.btrfsremotebackup.policy
    rm -f "$PREFIX"/share/applications/io.github.euku.BtrfsRemoteBackup.desktop
    rm -f "$SYSCONFDIR"/xdg/autostart/io.github.euku.BtrfsRemoteBackup.desktop
    rm -f "$PREFIX"/share/knotifications6/btrfs-remote-backup.notifyrc
    rm -f "$PREFIX"/share/kservices5/ServiceMenus/btrfs-remote-backup-restore.desktop
    rm -f "$PREFIX"/share/kio/servicemenus/btrfs-remote-backup-restore.desktop
    rm -rf "$PREFIX"/share/plasma/plasmoids/io.github.euku.btrfsremotebackup
    rm -f "$PREFIX"/share/locale/*/LC_MESSAGES/btrfs-remote-backup.mo
    rm -rf "$PREFIX/share/btrfs-remote-backup"
    rm -rf "$PREFIX/share/doc/btrfs-remote-backup"  # example config of older versions
    # Like the installation: PEP 668 makes pip refuse without the flag, and
    # older pip versions do not know it.
    pip uninstall -y --break-system-packages btrfs-remote-backup 2>/dev/null \
        || pip uninstall -y btrfs-remote-backup 2>/dev/null || true
    if command -v btrfs-remote-backup-daemon >/dev/null \
        && [[ "$(command -v btrfs-remote-backup-daemon)" == /usr/local/* ]]; then
        echo "warning: pip could not remove the Python package; run" >&2
        echo "  sudo pip uninstall --break-system-packages btrfs-remote-backup" >&2
    fi
    echo "Uninstalled. Configuration in $SYSCONFDIR/btrfs-remote-backup and"
    echo "state in $STATEDIR were kept; remove them manually if desired."
    exit 0
fi

command -v btrfs >/dev/null || die "btrfs-progs is required"
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' \
    || die "Python 3.11 or newer is required"

echo ">> Installing Python package (with GUI dependencies)"
pip install --break-system-packages '.[gui]' 2>/dev/null || pip install '.[gui]'

echo ">> Compiling i18n translations"
python3 po/compile_mo.py 2>/dev/null || true
for mo in po/*/LC_MESSAGES/btrfs-remote-backup.mo; do
    if [[ -f "$mo" ]]; then
        lang=$(echo "$mo" | cut -d/ -f2)
        install -Dm644 "$mo" "$PREFIX/share/locale/$lang/LC_MESSAGES/btrfs-remote-backup.mo"
    fi
done

echo ">> Installing data files"
install -Dm644 data/config/config.example.toml \
    "$PREFIX/share/btrfs-remote-backup/config.example.toml"

# Resolve where pip actually placed the console_script, because on Debian/
# Ubuntu --break-system-packages installs into /usr/local/bin while the
# unit template hardcodes /usr/bin.  Substitute the real path into the
# unit file before installing it so ExecStart always points at an
# existing binary (the status=203/EXEC footgun).
DAEMON_BIN="$(command -v btrfs-remote-backup-daemon || true)"
if [[ -z "$DAEMON_BIN" ]]; then
    die "could not locate btrfs-remote-backup-daemon on PATH after pip install"
fi
echo ">> Daemon binary: $DAEMON_BIN"

install -Dm644 /dev/stdin "$SYSCONFDIR/systemd/system/btrfs-remote-backup-daemon.service" <<EOF
[Unit]
Description=Btrfs Remote Backup service
Documentation=https://github.com/euku/btrfs-remote-backup
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=$DAEMON_BIN
Restart=on-failure
RestartSec=10

# Hardening. btrfs send/receive and snapshot creation need CAP_SYS_ADMIN, and
# reading every file to snapshot needs CAP_DAC_READ_SEARCH. A local btrfs
# receive recreates every file as its owner had it: it writes into directories
# owned by other users (CAP_DAC_OVERRIDE), chowns and chmods them (CAP_CHOWN,
# CAP_FOWNER), keeps setuid/setgid bits (CAP_FSETID; without it the kernel
# strips them silently), restores file capabilities such as ping's
# security.capability (CAP_SETFCAP) and device nodes (CAP_MKNOD).
# RestrictSUIDSGID= must stay off for the same reason: it makes the receive of
# any setuid binary or setgid directory fail with EPERM.
NoNewPrivileges=yes
CapabilityBoundingSet=CAP_SYS_ADMIN CAP_DAC_READ_SEARCH CAP_DAC_OVERRIDE CAP_FOWNER CAP_CHOWN CAP_FSETID CAP_SETFCAP CAP_MKNOD
ProtectSystem=strict
# File restores write into the folder the user picked, normally below their
# home (the default is ~/Restored <snapshot>). ProtectHome=read-only cannot be
# kept for that: it mounts /home itself read-only, and a ReadWritePaths= entry
# for the very same path does not win against it. Without it, strict keeps
# /home and /root read-only and only the deeper ReadWritePaths=-/home below
# reopens /home; /run/user, which ReadWritePaths=/run would open, is closed
# again explicitly.
ProtectHome=no
Environment=BTRFS_REMOTE_BACKUP_DAEMON=1
ReadWritePaths=/var/lib/btrfs-remote-backup /run /mnt -/media
# SetRetention and SetSchedule save the configuration and the timer's
# schedule drop-in; both directories are created on installation.
ReadWritePaths=-/etc/btrfs-remote-backup -/etc/systemd/system/btrfs-remote-backup.timer.d
ReadWritePaths=-/home
ReadOnlyPaths=-/run/user
PrivateTmp=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictNamespaces=yes
RestrictRealtime=yes
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
SystemCallFilter=@system-service
SystemCallErrorNumber=EPERM
LockPersonality=yes

[Install]
WantedBy=multi-user.target
EOF

trigger_unit=$(mktemp)
cp data/systemd/btrfs-remote-backup.service "$trigger_unit"
sed -i "s#^ExecStart=.*#ExecStart=$DAEMON_BIN --trigger#" "$trigger_unit"
install -Dm644 "$trigger_unit" \
    "$SYSCONFDIR/systemd/system/btrfs-remote-backup.service"
rm -f "$trigger_unit"
# Remote provisioning assets are installed locally and uploaded by setup; the
# runtime daemon never executes them and never chooses a receiver path.
install -Dm755 remote/btrfs-remote-backup-helper \
    "$PREFIX/share/btrfs-remote-backup/btrfs-remote-backup-helper"
install -Dm755 remote/setup-remote.sh \
    "$PREFIX/share/btrfs-remote-backup/setup-remote.sh"
install -Dm755 remote/uninstall-remote.sh \
    "$PREFIX/share/btrfs-remote-backup/uninstall-remote.sh"
install -Dm644 data/systemd/btrfs-remote-backup.timer \
    "$SYSCONFDIR/systemd/system/btrfs-remote-backup.timer"
remove_legacy_names
install -Dm644 data/dbus/io.github.euku.BtrfsRemoteBackup1.conf \
    "$SYSCONFDIR/dbus-1/system.d/io.github.euku.BtrfsRemoteBackup1.conf"
install -Dm644 data/polkit/io.github.euku.btrfsremotebackup.policy \
    "$PREFIX/share/polkit-1/actions/io.github.euku.btrfsremotebackup.policy"
install -Dm644 data/applications/io.github.euku.BtrfsRemoteBackup.desktop \
    "$PREFIX/share/applications/io.github.euku.BtrfsRemoteBackup.desktop"
install -Dm644 data/applications/io.github.euku.BtrfsRemoteBackup.desktop \
    "$SYSCONFDIR/xdg/autostart/io.github.euku.BtrfsRemoteBackup.desktop"
install -Dm644 data/notifyrc/btrfs-remote-backup.notifyrc \
    "$PREFIX/share/knotifications6/btrfs-remote-backup.notifyrc"
install -Dm644 data/servicemenus/btrfs-remote-backup-restore.desktop \
    "$PREFIX/share/kservices5/ServiceMenus/btrfs-remote-backup-restore.desktop"
install -Dm644 data/servicemenus/btrfs-remote-backup-restore.desktop \
    "$PREFIX/share/kio/servicemenus/btrfs-remote-backup-restore.desktop"

mkdir -p "$PREFIX/share/plasma/plasmoids/io.github.euku.btrfsremotebackup"
cp -r data/plasma/plasmoids/io.github.euku.btrfsremotebackup/* \
    "$PREFIX/share/plasma/plasmoids/io.github.euku.btrfsremotebackup/"

install -dm755 "$STATEDIR"
# Written by the hardened daemon (SetRetention, SetSchedule); its unit can
# only allow write access to directories that exist when it starts.
install -dm755 "$SYSCONFDIR/btrfs-remote-backup" \
    "$SYSCONFDIR/systemd/system/btrfs-remote-backup.timer.d"

if [[ ! -f "$SYSCONFDIR/btrfs-remote-backup/config.toml" ]]; then
    install -Dm640 data/config/config.example.toml \
        "$SYSCONFDIR/btrfs-remote-backup/config.toml"
    echo ">> Wrote example config to $SYSCONFDIR/btrfs-remote-backup/config.toml"
    NEW_CONFIG=1
fi

echo ">> Reloading system services"
systemctl daemon-reload
command -v busctl >/dev/null && systemctl reload dbus 2>/dev/null || true

cat <<MSG

Installed.

Next steps:
  1. Edit $SYSCONFDIR/btrfs-remote-backup/config.toml (or run btrfs-remote-backup setup,
     or use the tray applet: Settings -> Destination -> Run Remote Setup Wizard)
  2. btrfs-remote-backup check
  3. sudo btrfs-remote-backup backup --full        # first, full transfer
  4. sudo systemctl enable --now btrfs-remote-backup-daemon.service
     (the daemon enables btrfs-remote-backup.timer for the configured schedule)
  5. Log out and back in to start the tray applet (or run
     btrfs-remote-backup-tray manually).

For a remote destination the setup wizard provisions the receiver on the
destination host through an administrator SSH account (see README.md,
"Remote setup").
MSG
[[ -n "${NEW_CONFIG:-}" ]] && echo "Remember: the shipped config is an example, not a working setup."
if systemctl is-active --quiet btrfs-remote-backup-daemon.service; then
    echo "The daemon is still running the previous version; restart it when no"
    echo "backup is running: sudo systemctl restart btrfs-remote-backup-daemon.service"
fi
exit 0
