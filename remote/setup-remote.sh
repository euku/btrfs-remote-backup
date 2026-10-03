#!/bin/bash
# Remote host setup script for btrfs-remote-backup.
#
# Automates setting up a dedicated backup user, target Btrfs directory,
# downloading/installing the allow-listed helper script, setting sudoers,
# generating SSH keys automatically, and configuring restricted authorized_keys.
#
# Usage:
#   curl -sSL https://raw.githubusercontent.com/euku/btrfs-remote-backup/main/remote/setup-remote.sh | sudo bash
#   OR
#   sudo ./remote/setup-remote.sh

set -euo pipefail

die() { echo "error: $*" >&2; exit 1; }
[[ $EUID -eq 0 ]] || die "this script must be run as root"

echo "=== btrfs-remote-backup: Remote Host Setup ==="
echo

# 1. Checks
command -v btrfs >/dev/null || die "btrfs-progs is required on the remote backup host"

# 2. Interactive Prompts
if [[ -t 0 ]]; then
    read -rp "Backup user name [default: backup]: " BACKUP_USER
    BACKUP_USER="${BACKUP_USER:-backup}"

    read -rp "Backup destination directory (must be on Btrfs) [default: /mnt/backup-disk/btrfs-remote-backup]: " BACKUP_PATH
    BACKUP_PATH="${BACKUP_PATH:-/mnt/backup-disk/btrfs-remote-backup}"

    read -rp "Public SSH key for client (optional, leave empty to generate automatically): " CLIENT_PUB_KEY
else
    BACKUP_USER="${BACKUP_USER:-backup}"
    BACKUP_PATH="${BACKUP_PATH:-/mnt/backup-disk/btrfs-remote-backup}"
    CLIENT_PUB_KEY="${CLIENT_PUB_KEY:-}"
fi

# 3. Create backup user if missing
if ! id "$BACKUP_USER" &>/dev/null; then
    echo ">> Creating dedicated user '$BACKUP_USER'..."
    useradd -r -m -s /bin/bash "$BACKUP_USER"
else
    echo ">> User '$BACKUP_USER' already exists."
fi

# 4. Prepare target directory
echo ">> Creating target directory $BACKUP_PATH..."
mkdir -p "$BACKUP_PATH"
chown -R "$BACKUP_USER:$BACKUP_USER" "$BACKUP_PATH"

# 5. Install helper script
HELPER_DEST="/usr/local/sbin/btrfs-remote-backup-helper"
if [[ -f "remote/btrfs-remote-backup-helper" ]]; then
    echo ">> Installing local btrfs-remote-backup-helper..."
    cp "remote/btrfs-remote-backup-helper" "$HELPER_DEST"
elif [[ -f "btrfs-remote-backup-helper" ]]; then
    echo ">> Installing local btrfs-remote-backup-helper..."
    cp "btrfs-remote-backup-helper" "$HELPER_DEST"
else
    echo ">> Downloading btrfs-remote-backup-helper from GitHub..."
    curl -sSL "https://raw.githubusercontent.com/euku/btrfs-remote-backup/main/remote/btrfs-remote-backup-helper" -o "$HELPER_DEST"
fi

chmod 755 "$HELPER_DEST"
sed -i "s|^BACKUP_ROOT=.*|BACKUP_ROOT=\"$BACKUP_PATH\"|" "$HELPER_DEST"

# 6. Sudoers rule for helper
echo ">> Configuring sudoers entry for $BACKUP_USER..."
SUDOERS_FILE="/etc/sudoers.d/btrfs-remote-backup"
echo "$BACKUP_USER ALL=(root) NOPASSWD: $HELPER_DEST" > "$SUDOERS_FILE"
chmod 440 "$SUDOERS_FILE"

# 7. SSH key generation & authorized_keys setup
USER_HOME=$(eval echo "~$BACKUP_USER")
SSH_DIR="$USER_HOME/.ssh"
AUTH_KEYS="$SSH_DIR/authorized_keys"
KEY_FILE="$SSH_DIR/id_ed25519"

mkdir -p "$SSH_DIR"
chmod 700 "$SSH_DIR"
touch "$AUTH_KEYS"
chmod 600 "$AUTH_KEYS"

if [[ -z "${CLIENT_PUB_KEY:-}" ]]; then
    if [[ ! -f "$KEY_FILE" ]]; then
        echo ">> Automatically generating SSH key pair at $KEY_FILE..."
        ssh-keygen -t ed25519 -N "" -f "$KEY_FILE" -C "btrfs-remote-backup"
    fi
    CLIENT_PUB_KEY=$(cat "$KEY_FILE.pub")
fi

# Pass BACKUP_PATH through to the helper even though sudo strips most of the
# environment -- otherwise the helper falls back to its compiled-in default
# and rejects every path with "path outside backup root".
# Single-quote BACKUP_PATH so paths with spaces/shell characters survive
# sshd's command= processing intact.
RESTRICTED_ENTRY="command=\"BTRFS_REMOTE_BACKUP_ROOT='$BACKUP_PATH' sudo -n $HELPER_DEST\",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty $CLIENT_PUB_KEY"
if ! grep -qF "$CLIENT_PUB_KEY" "$AUTH_KEYS"; then
    echo "$RESTRICTED_ENTRY" >> "$AUTH_KEYS"
    echo ">> Added SSH public key to $AUTH_KEYS"
fi

chown -R "$BACKUP_USER:$BACKUP_USER" "$SSH_DIR"

cat <<MSG

=== Remote Setup Complete ===

Target directory : $BACKUP_PATH
Helper script    : $HELPER_DEST
Backup user      : $BACKUP_USER
SSH Public Key   : $CLIENT_PUB_KEY

Target host is ready to receive backups!
MSG
