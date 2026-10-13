#!/usr/bin/env bash
# Install the canonical btrfs-remote-backup receiver on a destination host.
#
# This script is intended to be invoked by the local setup wizard through an
# administrator SSH connection, or explicitly on the destination:
#
#   sudo ./remote/setup-remote.sh \
#     --path /mnt/backup-disk/btrfs-remote-backup \
#     --public-key-file /path/to/client.id_ed25519.pub
#
# It is idempotent, does not recursively chown an existing backup disk, and
# never embeds the destination path in an SSH command or environment override.

set -euo pipefail

BACKUP_USER="btrfs-backup"
BACKUP_PATH=""
PUBLIC_KEY_FILE=""
PUBLIC_KEY=""
RECEIVER_SOURCE=""
UNINSTALL_SOURCE=""
KEEP_ALL_HOURS=24
KEEP_HOURLY=48
KEEP_DAILY=14
KEEP_WEEKLY=8
KEEP_MONTHLY=12
KEEP_YEARLY=3

usage() {
    cat >&2 <<'USAGE'
Usage: setup-remote.sh --path ABSOLUTE_BTRFS_PATH (--public-key-file FILE | --public-key-stdin)

Options:
  --path PATH              destination namespace on a mounted Btrfs filesystem
  --public-key-file FILE   client public key to authorize
  --public-key-stdin       read one public key line from stdin
  --receiver-source FILE  receiver script to install (default: repository copy)
  --uninstall-source FILE uninstall script to place in the account home
                           (default: uninstall-remote.sh next to this script)
  --keep-all-hours N       initial retention policy
  --keep-hourly N
  --keep-daily N
  --keep-weekly N
  --keep-monthly N
  --keep-yearly N
USAGE
}

die() { echo "error: $*" >&2; exit 1; }
[[ $EUID -eq 0 ]] || die "run as root on the destination"

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
while [[ $# -gt 0 ]]; do
    case "$1" in
        --path) [[ $# -ge 2 ]] || die "--path requires a value"; BACKUP_PATH=$2; shift 2 ;;
        --public-key-file) [[ $# -ge 2 ]] || die "--public-key-file requires a value"; PUBLIC_KEY_FILE=$2; shift 2 ;;
        --public-key-stdin) PUBLIC_KEY_FILE=-; shift ;;
        --receiver-source) [[ $# -ge 2 ]] || die "--receiver-source requires a value"; RECEIVER_SOURCE=$2; shift 2 ;;
        --uninstall-source) [[ $# -ge 2 ]] || die "--uninstall-source requires a value"; UNINSTALL_SOURCE=$2; shift 2 ;;
        --keep-all-hours) KEEP_ALL_HOURS=$2; shift 2 ;;
        --keep-hourly) KEEP_HOURLY=$2; shift 2 ;;
        --keep-daily) KEEP_DAILY=$2; shift 2 ;;
        --keep-weekly) KEEP_WEEKLY=$2; shift 2 ;;
        --keep-monthly) KEEP_MONTHLY=$2; shift 2 ;;
        --keep-yearly) KEEP_YEARLY=$2; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) usage; die "unknown option: $1" ;;
    esac
done

[[ "$BACKUP_PATH" == /* ]] || die "--path must be an absolute path"
[[ "$BACKUP_PATH" != *$'\n'* && "$BACKUP_PATH" != *$'\r'* ]] || die "destination path contains a newline"
for value in "$KEEP_ALL_HOURS" "$KEEP_HOURLY" "$KEEP_DAILY" "$KEEP_WEEKLY" "$KEEP_MONTHLY" "$KEEP_YEARLY"; do
    [[ "$value" =~ ^[0-9]+$ ]] || die "retention values must be non-negative integers"
done

if [[ -z "$RECEIVER_SOURCE" ]]; then
    RECEIVER_SOURCE="$SCRIPT_DIR/btrfs-remote-backup-helper"
fi
[[ -f "$RECEIVER_SOURCE" ]] || die "receiver source not found: $RECEIVER_SOURCE"
command -v btrfs >/dev/null 2>&1 || die "btrfs-progs is required on the destination"
command -v realpath >/dev/null 2>&1 || die "realpath is required on the destination"

if [[ "$PUBLIC_KEY_FILE" == "-" ]]; then
    IFS= read -r PUBLIC_KEY || true
elif [[ -n "$PUBLIC_KEY_FILE" ]]; then
    [[ -f "$PUBLIC_KEY_FILE" ]] || die "public key file not found: $PUBLIC_KEY_FILE"
    IFS= read -r PUBLIC_KEY < "$PUBLIC_KEY_FILE" || true
else
    die "provide --public-key-file or --public-key-stdin"
fi
[[ "$PUBLIC_KEY" =~ ^(ssh-ed25519|ecdsa-sha2-nistp256|sk-ssh-ed25519@openssh.com)[[:space:]] ]] \
    || die "public key is not a supported SSH public key"

# Create the path but never recursively change ownership of pre-existing data.
mkdir -p -- "$BACKUP_PATH"
BACKUP_PATH=$(realpath -m -- "$BACKUP_PATH")
btrfs filesystem usage -- "$BACKUP_PATH" >/dev/null 2>&1 \
    || die "destination path is not on a usable Btrfs filesystem"
chmod 0700 -- "$BACKUP_PATH"

if ! id "$BACKUP_USER" >/dev/null 2>&1; then
    useradd --system --create-home --shell /bin/sh "$BACKUP_USER"
fi
passwd --lock "$BACKUP_USER" >/dev/null 2>&1 || true

HELPER_DEST="/usr/local/libexec/btrfs-remote-backup-receiver"
CONFIG_DIR="/etc/btrfs-remote-backup"
install -d -o root -g root -m 0755 /usr/local/libexec "$CONFIG_DIR"
install -o root -g root -m 0755 "$RECEIVER_SOURCE" "$HELPER_DEST"

write_atomic() {
    local destination=$1 mode=$2
    local parent tmp
    parent=$(dirname -- "$destination")
    install -d -o root -g root -m 0755 "$parent"
    tmp=$(mktemp "$parent/.btrfs-remote-backup.XXXXXX")
    cat > "$tmp"
    chown root:root "$tmp"
    chmod "$mode" "$tmp"
    mv -f -- "$tmp" "$destination"
}

write_atomic "$CONFIG_DIR/receiver.conf" 0644 <<EOF
protocol=1
root=$BACKUP_PATH
retention_file=$CONFIG_DIR/retention.conf
EOF
write_atomic "$CONFIG_DIR/retention.conf" 0644 <<EOF
keep_all_hours=$KEEP_ALL_HOURS
keep_hourly=$KEEP_HOURLY
keep_daily=$KEEP_DAILY
keep_weekly=$KEEP_WEEKLY
keep_monthly=$KEEP_MONTHLY
keep_yearly=$KEEP_YEARLY
EOF

SUDOERS_FILE="/etc/sudoers.d/btrfs-remote-backup"
# sudo resets the environment.  Keeping SSH_ORIGINAL_COMMAND lets the receiver
# see, and refuse, a remote command the client asked for; it only tests the
# variable for emptiness.
write_atomic "$SUDOERS_FILE" 0440 <<EOF
Defaults!$HELPER_DEST env_keep += "SSH_ORIGINAL_COMMAND"
$BACKUP_USER ALL=(root) NOPASSWD: $HELPER_DEST --stdio
EOF
if command -v visudo >/dev/null 2>&1; then
    visudo -cf "$SUDOERS_FILE" >/dev/null || die "sudoers validation failed"
fi

USER_HOME=$(getent passwd "$BACKUP_USER" | cut -d: -f6)
[[ -n "$USER_HOME" && "$USER_HOME" == /* ]] || die "could not determine backup account home"
SSH_DIR="$USER_HOME/.ssh"
AUTH_KEYS="$SSH_DIR/authorized_keys"
# sshd reads authorized_keys with the account's privileges, so the account
# needs read access.  Root keeps ownership so the account cannot change its
# forced command; group read satisfies sshd StrictModes.
BACKUP_GROUP=$(id -gn "$BACKUP_USER")
install -d -o root -g "$BACKUP_GROUP" -m 0750 "$SSH_DIR"
chown root:"$BACKUP_GROUP" "$SSH_DIR"
chmod 0750 "$SSH_DIR"
touch "$AUTH_KEYS"
chown root:"$BACKUP_GROUP" "$AUTH_KEYS"
chmod 0640 "$AUTH_KEYS"
KEY_OPTIONS="command=\"/usr/bin/sudo -n $HELPER_DEST --stdio\",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty,no-user-rc"
if ! grep -Fq -- "$PUBLIC_KEY" "$AUTH_KEYS"; then
    printf '%s %s\n' "$KEY_OPTIONS" "$PUBLIC_KEY" >> "$AUTH_KEYS"
fi
chown root:"$BACKUP_GROUP" "$AUTH_KEYS"
chmod 0640 "$AUTH_KEYS"

# Uninstall instructions for the administrator, kept in the helper account's
# home.  Both files are root-owned so the SSH account cannot alter them.
UNINSTALL_SCRIPT="$USER_HOME/uninstall-btrfs-remote-backup.sh"
[[ -n "$UNINSTALL_SOURCE" ]] || UNINSTALL_SOURCE="$SCRIPT_DIR/uninstall-remote.sh"
if [[ -f "$UNINSTALL_SOURCE" ]]; then
    install -o root -g root -m 0755 "$UNINSTALL_SOURCE" "$UNINSTALL_SCRIPT"
else
    echo "warning: uninstall script not found: $UNINSTALL_SOURCE" >&2
fi
write_atomic "$USER_HOME/UNINSTALL.txt" 0644 <<EOF
Uninstalling the btrfs-remote-backup remote helper
===================================================

Run as root (or with sudo) on this host:

    sudo $UNINSTALL_SCRIPT

This removes the receiver ($HELPER_DEST), the configuration in $CONFIG_DIR,
the sudoers rule, the prune timer and service, and the authorized SSH key.
Your backups in $BACKUP_PATH are NOT deleted.

Options:
    --remove-user   also delete the "$BACKUP_USER" account and this home directory
    --yes           do not ask for confirmation

To delete the backup data as well, remove the subvolumes yourself, e.g.:
    sudo btrfs subvolume delete $BACKUP_PATH/<source>/<snapshot>
EOF

# Retention runs on the destination as root as well as after successful daemon
# jobs.  The timer is a safety net, not an SSH command surface.
install -d -o root -g root -m 0755 /etc/systemd/system
write_atomic /etc/systemd/system/btrfs-remote-backup-prune.service 0644 <<EOF
[Unit]
Description=Prune btrfs-remote-backup snapshots
After=local-fs.target

[Service]
Type=oneshot
ExecStart=$HELPER_DEST --prune
EOF
write_atomic /etc/systemd/system/btrfs-remote-backup-prune.timer 0644 <<'EOF'
[Unit]
Description=Prune btrfs-remote-backup snapshots daily

[Timer]
OnCalendar=daily
Persistent=true
RandomizedDelaySec=30m
Unit=btrfs-remote-backup-prune.service

[Install]
WantedBy=timers.target
EOF
if command -v systemctl >/dev/null 2>&1; then
    systemctl daemon-reload || true
    systemctl enable --now btrfs-remote-backup-prune.timer || true
fi
if command -v logger >/dev/null 2>&1; then
    logger -t btrfs-remote-backup-setup -p user.notice -- \
        "receiver installed for account $BACKUP_USER at $BACKUP_PATH by ${SUDO_USER:-root}" \
        </dev/null || true
fi

cat <<MSG
Remote receiver installed.

Account          : $BACKUP_USER
Destination root : $BACKUP_PATH
Receiver         : $HELPER_DEST
Protocol         : BRB/1
Helper version   : $("$HELPER_DEST" --version 2>/dev/null || echo unknown)
Uninstall        : see $USER_HOME/UNINSTALL.txt
Retention        : all ${KEEP_ALL_HOURS}h, hourly ${KEEP_HOURLY}, daily ${KEEP_DAILY}, weekly ${KEEP_WEEKLY}, monthly ${KEEP_MONTHLY}, yearly ${KEEP_YEARLY}
MSG
