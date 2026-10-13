#!/usr/bin/env bash
# Remove the btrfs-remote-backup receiver from this destination host.
#
# Installed by setup-remote.sh into the helper account's home directory.  Run
# as root:  sudo ./uninstall-btrfs-remote-backup.sh [--remove-user] [--yes]
#
# Backup data below the destination root is never deleted.

set -euo pipefail

BACKUP_USER="btrfs-backup"
HELPER_DEST="/usr/local/libexec/btrfs-remote-backup-receiver"
CONFIG_DIR="/etc/btrfs-remote-backup"
SUDOERS_FILE="/etc/sudoers.d/btrfs-remote-backup"
UNIT_DIR="/etc/systemd/system"
REMOVE_USER=0
ASSUME_YES=0

die() { echo "error: $*" >&2; exit 1; }

# Everything lives in a function so bash has read the whole script before the
# account home (and this file) may be deleted.
main() {
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --remove-user) REMOVE_USER=1 ;;
            --yes|-y) ASSUME_YES=1 ;;
            -h|--help)
                echo "Usage: $0 [--remove-user] [--yes]"
                return 0 ;;
            *) die "unknown option: $1" ;;
        esac
        shift
    done
    [[ $EUID -eq 0 ]] || die "run as root (sudo $0)"

    local root=""
    if [[ -r "$CONFIG_DIR/receiver.conf" ]]; then
        root=$(sed -n 's/^root=//p' "$CONFIG_DIR/receiver.conf" | head -n1)
    fi
    echo "This removes the btrfs-remote-backup receiver, its configuration, sudoers rule,"
    echo "prune timer and SSH key.${root:+ Backups in $root are kept.}"
    if (( REMOVE_USER )); then
        echo "The account $BACKUP_USER and its home directory will be deleted."
    fi
    if (( ! ASSUME_YES )); then
        read -r -p "Continue? [y/N] " answer
        [[ "$answer" == y || "$answer" == Y ]] || die "aborted"
    fi

    if command -v systemctl >/dev/null 2>&1; then
        systemctl disable --now btrfs-remote-backup-prune.timer >/dev/null 2>&1 || true
        systemctl stop btrfs-remote-backup-prune.service >/dev/null 2>&1 || true
    fi
    rm -f -- "$UNIT_DIR/btrfs-remote-backup-prune.timer" \
        "$UNIT_DIR/btrfs-remote-backup-prune.service"
    if command -v systemctl >/dev/null 2>&1; then
        systemctl daemon-reload >/dev/null 2>&1 || true
    fi

    rm -f -- "$SUDOERS_FILE" "$HELPER_DEST"
    rm -rf -- "$CONFIG_DIR"

    if id "$BACKUP_USER" >/dev/null 2>&1; then
        local home
        home=$(getent passwd "$BACKUP_USER" | cut -d: -f6)
        if [[ -n "$home" && "$home" == /* ]]; then
            rm -rf -- "$home/.ssh"
        fi
        if (( REMOVE_USER )); then
            userdel -r "$BACKUP_USER" 2>/dev/null || userdel "$BACKUP_USER" \
                || echo "warning: could not delete account $BACKUP_USER" >&2
        elif [[ -n "$home" && "$home" == /* ]]; then
            rm -f -- "$home/UNINSTALL.txt" "$home/uninstall-btrfs-remote-backup.sh"
        fi
    fi
    if command -v logger >/dev/null 2>&1; then
        logger -t btrfs-remote-backup-setup -p user.notice -- \
            "receiver removed by ${SUDO_USER:-root}${root:+ (backups in $root kept)}" \
            </dev/null || true
    fi
    echo "btrfs-remote-backup receiver removed."
}

main "$@"
exit $?
