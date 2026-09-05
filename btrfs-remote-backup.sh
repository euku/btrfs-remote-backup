#!/bin/bash

# ================= CONFIGURATION =================
# Remote User and Host
REMOTE_USER="eugo"
REMOTE_HOST="192.168.178.100"
REMOTE_PORT="33322"
SSH_KEY="/home/eugo/.ssh/id_rsync_backup_to_raspi"

# Remote Destination Directory (Must be a Btrfs filesystem!)
REMOTE_DEST="/mnt/1tb_ssd/btrfs-send-tuxedo-nb-2025"
SNAPSHOT_BASE="/mnt/btrfs_snapshots"

# Timestamp for this run (Global constant for consistency across subvolumes)
CURRENT_TS=$(date '+%Y-%m-%d_%H-%M-%S')
# =================================================
LOCKFILE="/var/run/btrfs_backup.lock"
MAX_LOCK_AGE_SECONDS=86400 # 24 hours
# STRICT ERROR HANDLING
set -o pipefail  # Catch errors in pipe chains (btrfs send | ssh)

# ================= LOGGING & UTILS =================
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
BLUE='\033[0;34m'
NC='\033[0m' # No Color

log() {
    local level=$1
    local msg=$2
    local color=$NC
    local ts=$(date '+%Y-%m-%d %H:%M:%S')

    case $level in
        "INFO") color=$NC ;;
        "SUCCESS") color=$GREEN ;;
        "WARN") color=$YELLOW ;;
        "ERROR") color=$RED ;;
        "DEBUG") color=$BLUE ;;
    esac

    echo -e "${color}[$ts] [$level] $msg${NC}"
}

# Helper to run remote commands via SSH
ssh_exec() {
    local cmd=$1
    ssh -p "$REMOTE_PORT" -i "$SSH_KEY" "$REMOTE_USER@$REMOTE_HOST" "$cmd"
    # if the SSD is locally attached:
    #eval "$cmd"
}

# ================= CORE FUNCTIONS =================

create_local_snapshot() {
    local live_subvol=$1
    local snapshot_path=$2

    log "INFO" "Creating Read-Only local snapshot..."

    if [ ! -d "$live_subvol" ]; then
        log "ERROR" "Source subvolume $live_subvol does not exist."
        return 1
    fi

    if btrfs subvolume snapshot -r "$live_subvol" "$snapshot_path" > /dev/null; then
        log "SUCCESS" "Snapshot created: $snapshot_path"
        return 0
    else
        log "ERROR" "Failed to create local snapshot."
        return 1
    fi
}

prepare_remote_env() {
    local remote_base=$1
    local remote_temp=$2
    # Extract retention parameters passed from sync_subvolume
    local limit_keep_all=$3
    local limit_keep_daily=$4
    local limit_keep_weekly=$5

    log "INFO" "Preparing remote directory structure at $remote_base..."

    # 1. Ensure the directories exist first
    ssh_exec "sudo mkdir -p '$remote_base' && sudo mkdir -p '$remote_temp'"

    # 2. SNAPSHOT ROTATION / PRUNING
    log "INFO" "Checking for old snapshots to prune in $remote_base..."

    # Get list of remote snapshots, sorted by name descending (Newest -> Oldest)
    # This sort order is CRITICAL for the logic below to work (keep latest)
    local remote_snaps
    remote_snaps=$(ssh_exec "ls -1 '$remote_base' | grep -E '^20[0-9]{2}-.*' | sort -r")

    local current_seconds=$(date +%s)

    # Associative arrays to track retention limits
    declare -A kept_days
    declare -A weekly_counts

    # Loop through snapshots (Newest to Oldest)
    for snap in $remote_snaps; do
        # Convert folder name (YYYY-MM-DD_HH-MM-SS) to parseable date
        # 1. Replace _ with space. 2. Replace first two - in time part with :
        local clean_date_str=$(echo "$snap" | sed 's/_/ /; s/-/:/3; s/-/:/3')

        local snap_seconds=$(date -d "$clean_date_str" +%s 2>/dev/null)

        # Skip if date parsing failed
        if [ -z "$snap_seconds" ]; then
            log "ERROR" "FAILED parsing $snap"
            continue;
        fi

        local age_sec=$((current_seconds - snap_seconds))
        local DELETE=false

        if [ $age_sec -lt $limit_keep_all ]; then
            # --- LAST 24 HOURS (Default): Keep All ---
            # No action needed
            DELETE=false

        elif [ $age_sec -lt $limit_keep_daily ]; then
            # --- LAST 7 DAYS (Default): Keep 1 per day ---
            # Get the specific Day (YYYY-MM-DD)
            local day_key=$(date -d "@$snap_seconds" +%Y-%m-%d)

            if [[ -z "${kept_days[$day_key]}" ]]; then
                # We haven't kept a snapshot for this day yet (and since we sort desc, this is the latest)
                kept_days[$day_key]=1
                DELETE=false
            else
                # We already have the latest snapshot for this day
                DELETE=true
            fi

        elif [ $age_sec -lt $limit_keep_weekly ]; then
            # --- LAST 3 WEEKS (Default): Keep 3 per week ---
            # Get Year-WeekNumber
            local week_key=$(date -d "@$snap_seconds" +%Y-%V)
            local count=${weekly_counts[$week_key]:-0}

            if [ $count -lt 3 ]; then
                weekly_counts[$week_key]=$((count + 1))
                DELETE=false
            else
                DELETE=true
            fi

        else
            # --- OLDER THAN LIMIT_3: Delete ---
            DELETE=true
        fi

        if [ "$DELETE" = true ]; then
            log "INFO" "Pruning old snapshot: $snap"
            ssh_exec "sudo btrfs subvolume delete '$remote_base/$snap'"
        fi
    done

    # 3. Clean up transfer directory
    log "INFO" "Cleaning up any stale subvolumes in $remote_temp..."
    # 1. List all subvolumes inside the temp path
    # 2. Iterate and delete each one
    # 3. Finally, ensure the directory itself is clean
    ssh_exec "
        for subvol in \$(sudo btrfs subvolume list -o '$remote_temp' | awk '{print \$NF}'); do
            # The path from 'list' is relative to the FS root, we need to handle it carefully
            # Or simpler: find immediate children in the temp dir that are subvolumes
            sudo btrfs subvolume delete \"$remote_temp/\${subvol##*/}\" 2>/dev/null
        done

        # Catch-all: If there are regular files or failed directories, clean them too
        if [ -d '$remote_temp' ]; then
            sudo find '$remote_temp' -maxdepth 1 -mindepth 1 -exec rm -rf {} +
        fi
    "

    log "DEBUG" "Remote temp directory cleaned."
}

get_latest_remote_snapshot() {
    local remote_base=$1
    # Returns the latest timestamp folder name found on remote
    ssh_exec "ls -1 $remote_base | grep -E '^20[0-9]{2}-.*' | sort | tail -n 1"
}

perform_transfer() {
    local local_snap=$1
    local remote_temp=$2
    local parent_snap=$3 # Optional

    local send_cmd=""

    if [[ -z "$parent_snap" ]]; then
        # TODO read if parameter for 'is_full_send_enforced' was set from command line
        local is_full_send_enforced=0
        if [ $is_full_send_enforced -eq 0 ]; then
            log "ERROR" "Strategy: FULL SEND (No matching parent found). Stopping here"
            return 1
        else
            log "WARN" "Strategy: FULL SEND (No matching parent found)"
            send_cmd="btrfs send '$local_snap'"
        fi
    else
        log "INFO" "Strategy: INCREMENTAL SEND"
        log "DEBUG" "Parent: $parent_snap"
        log "DEBUG" "Target: $local_snap"

        # Ensure remote parent is Read-Only
        # Extract just the timestamp name for the remote path construction
        local parent_name=$(basename "$parent_snap")
        # We assume parent_snap path passed here is LOCAL, we need to ensure the REMOTE equivalent is RO.
        # However, the logic below assumes parent_snap is the path to the LOCAL snapshot used as base.

        # Note: Btrfs send requires the parent to be exact.
        send_cmd="btrfs send -p '$parent_snap' '$local_snap'"
    fi

    log "INFO" "Starting transfer... please wait."

    # Execute the pipe
    eval "$send_cmd" | ssh_exec "sudo btrfs receive '$remote_temp'"

    local exit_code=$?
    if [ $exit_code -eq 0 ]; then
        log "SUCCESS" "Data transfer complete."
        return 0
    else
        log "ERROR" "Transfer failed with exit code $exit_code"
        return 1
    fi
}

finalize_remote() {
    local remote_temp=$1
    local remote_final=$2

    log "INFO" "Renaming remote subvolume to final timestamp..."
    # We can't rename the subvolume as it is read-only. Also it has set a received_uuid, see:
    # https://www.reddit.com/r/btrfs/comments/1bkqor2/received_uuid_error_after_btrfs_send/
    # So we must create a new snapshot from the read-only subvolume in order to have it in the right
    # folder and keep the 'received_uuid'. Actually we are renaming it.

    # OLD: if ssh_exec "sudo mv '$remote_temp' '$remote_final'"; then
    if ssh_exec "sudo btrfs subvolume snapshot -r '$remote_temp' '$remote_final' && sudo btrfs subvolume delete '$remote_temp'"; then
        log "SUCCESS" "Remote finalized: $remote_final"
    else
        log "ERROR" "Failed to rename remote subvolume."
        return 1
    fi
}

cleanup_local_parent() {
    local parent_path=$1
    if [[ -n "$parent_path" && -d "$parent_path" ]]; then
        log "INFO" "Cleaning up old local parent snapshot to save space..."
        btrfs subvolume delete "$parent_path" > /dev/null
        log "SUCCESS" "Deleted $parent_path"
    fi
}

# ================= MAIN CONTROLLER =================

sync_subvolume() {
    local LOCAL_LIVE_SUBVOL=$1      # e.g. /
    local SUBVOL_NAME=$2            # e.g. root

    # retention parameters
    local limit_keep_all=$3
    local limit_keep_daily=$4
    local limit_keep_weekly=$5

    log "INFO" "=== Processing Subvolume: $SUBVOL_NAME ==="

    # 1. Define Paths
    local LOCAL_SNAP_DIR="$SNAPSHOT_BASE/$SUBVOL_NAME"
    local NEW_SNAP_PATH="$LOCAL_SNAP_DIR/$CURRENT_TS"
    local REMOTE_SNAP_BASE="$REMOTE_DEST/$SUBVOL_NAME"
    local REMOTE_TEMP_PATH="$REMOTE_SNAP_BASE/transfer" # Temporary receive location

    mkdir -p "$LOCAL_SNAP_DIR"

    # 2. Create Local Snapshot
    create_local_snapshot "$LOCAL_LIVE_SUBVOL" "$NEW_SNAP_PATH" || return 1

    # 3. Prepare Remote (Passing retention parameters)
    prepare_remote_env "$REMOTE_SNAP_BASE" "$REMOTE_TEMP_PATH" "$limit_keep_all" "$limit_keep_daily" "$limit_keep_weekly"

    # 4. Determine Parent (Sync Strategy)
    local LAST_REMOTE_TS=$(get_latest_remote_snapshot "$REMOTE_SNAP_BASE")
    local LOCAL_PARENT_PATH=""

    if [[ -n "$LAST_REMOTE_TS" ]]; then
        local POTENTIAL_PARENT="$LOCAL_SNAP_DIR/$LAST_REMOTE_TS"
        if [[ -d "$POTENTIAL_PARENT" ]]; then
            LOCAL_PARENT_PATH="$POTENTIAL_PARENT"
            log "INFO" "Found matching parent on both sides: $LAST_REMOTE_TS"
        else
            log "WARN" "Remote has $LAST_REMOTE_TS, but it is missing locally. Falling back to Full Send."
        fi
    else
        log "INFO" "No remote snapshots found."
    fi

    # 5. Execute Transfer
    if ! perform_transfer "$NEW_SNAP_PATH" "$REMOTE_TEMP_PATH" "$LOCAL_PARENT_PATH"; then
        # FAILURE HANDLING
        log "WARN" "Performing cleanup after failure..."
        ssh_exec "if [ -e '$REMOTE_TEMP_PATH/$CURRENT_TS' ]; then sudo btrfs subvolume delete '$REMOTE_TEMP_PATH/$CURRENT_TS'; fi"
        btrfs subvolume delete "$NEW_SNAP_PATH"
        log "ERROR" "Aborted processing for $SUBVOL_NAME"
        return 1
    fi

    # 6. Finalize (Rename on Remote)
    finalize_remote "$REMOTE_TEMP_PATH/$CURRENT_TS" "$REMOTE_SNAP_BASE/$CURRENT_TS"

    # 7. Cleanup Local Parent (Policy: Keep only latest snapshot locally)
    # Only delete the parent if we successfully sent an incremental update based on it
    cleanup_local_parent "$LOCAL_PARENT_PATH"

    log "SUCCESS" "=== Finished $SUBVOL_NAME ==="
    echo "" # Empty line for spacing
}

cleanup_lock() {
    log "DEBUG" "Cleaning up lock file."
    rm -f "$LOCKFILE"
}

# ================= EXECUTION =================
echo -e "${GREEN}=== Starting Backup Run [$CURRENT_TS] ===${NC}"

# 1. Check if user is root (required for btrfs commands)
if [[ $EUID -ne 0 ]]; then
   log "ERROR" "This script must be run as root."
   exit 1
fi

# 2. Check if lockfile exists
if [ -f "$LOCKFILE" ]; then
    PID=$(cat "$LOCKFILE")

    # 1b. Check if the process is actually running
    if ps -p "$PID" > /dev/null 2>&1; then
        # 1c. Process is running, check how long it's been alive
        # Stat -c %Y gets the modification time of the lockfile
        LOCK_TIME=$(stat -c %Y "$LOCKFILE")
        NOW=$(date +%s)
        AGE=$((NOW - LOCK_TIME))

        if [ "$AGE" -gt "$MAX_LOCK_AGE_SECONDS" ]; then
            log "WARN" "Previous process ($PID) detected but is older than 24h. Assuming it is hanging. Killing it..."
            kill -9 "$PID" # Uncomment if you want to force kill the old one
        else
            log "ERROR" "Another instance (PID: $PID) is already running (Age: $((AGE/3600))h). Quitting."
            exit 1
        fi
    else
        log "WARN" "Stale lockfile found (Process $PID not running). Removing lock and continuing."
        rm -f "$LOCKFILE"
    fi
fi

# 4. Create/Update lockfile with current PID
echo $$ > "$LOCKFILE"

# 5. Ensure lock is removed on exit (Normal, Error, or Crash/Signal)
trap cleanup_lock EXIT SIGINT SIGTERM

### Actual execution ###

# Run Backups - Passing retention constants
# Retention Policy Limits (Seconds)
# 86400 = 1 Day (Keep all)
# 604800 = 7 Days (Keep 1 daily)
# 1814400 = 21 Days / 3 Weeks (Keep 3 weekly)
limit_keep_all="86400"
limit_keep_daily="604800"
limit_keep_weekly="1814400"

sync_subvolume "/" "root" "$limit_keep_all" "$limit_keep_daily" "$limit_keep_daily"
sync_subvolume "/home" "home" "$limit_keep_all" "$limit_keep_daily" "$limit_keep_weekly"

echo -e "${GREEN}=== Backup Run Finished ===${NC}"
