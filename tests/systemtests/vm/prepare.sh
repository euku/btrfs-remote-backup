#!/bin/bash
# Turn the pinned Debian cloud image into the system-test image.
#
# Runs once, as root, INSIDE the VM on its first boot (started by cloud-init,
# see run-vm.sh).  Never run it on a real machine: it installs packages,
# creates users and autologins, and marks the system as a disposable test VM.
#
#   $1  the output directory, shared read-write: receives the kernel, initrd
#       and command line that run-vm.sh boots directly afterwards

set -euo pipefail

OUT=$1
GUI=${BRB_PREPARE_GUI:-0}

log() { echo ">> prepare: $*"; }

export DEBIAN_FRONTEND=noninteractive
# Nothing may change the image behind the tests' back: no background upgrades
# (they would also hold the dpkg lock while we install).
systemctl disable --now unattended-upgrades.service apt-daily.timer \
    apt-daily-upgrade.timer 2>/dev/null || true
apt_get() { apt-get -o DPkg::Lock::Timeout=600 "$@"; }
log "installing packages"
apt_get update -qq
packages=(
    btrfs-progs zstd pv sshfs fuse3 rsync acl attr
    openssh-server openssh-client sudo
    dbus polkitd pkexec libnotify-bin
    python3 python3-pip python3-venv
    procps psmisc kmod util-linux e2fsprogs
)
if [[ "$GUI" == 1 ]]; then
    # S5: a real StatusNotifierWatcher (plasmashell) on an Xvfb display.
    packages+=(xvfb xauth plasma-workspace dbus-x11 x11-utils imagemagick)
fi
apt_get install -y -qq --no-install-recommends "${packages[@]}"

log "installing Python dependencies"
# The same dependencies install.sh pulls in, preinstalled so a test run does
# not depend on PyPI for anything but the build backend.
pip install --break-system-packages -q \
    'dbus-fast>=2.21' 'PyQt6>=6.5' 'qasync>=0.27' \
    'pytest>=8' 'pytest-asyncio>=0.23' 'setuptools>=68' wheel

log "marking the image as a system-test VM"
# Guard marker checked by tests/systemtests/conftest.py.  It exists only in
# this image; the guard also requires the kernel command line flag that only
# run-vm.sh passes.
cat > /etc/btrfs-remote-backup-systemtest <<'EOF'
This is a disposable btrfs-remote-backup system-test VM.
tests/systemtests/conftest.py refuses to run on any machine without this file.
EOF
printf '%s\n' btrfs loop > /etc/modules-load.d/btrfs-remote-backup-systemtest.conf

log "creating test users"
# alice: an ordinary user with an active local seat session (autologin on
# tty1), which polkit's allow_active applies to.  bob: an ordinary user who is
# never logged in locally.  Neither is in the sudo group (polkit's admins).
for user in alice bob; do
    id "$user" >/dev/null 2>&1 || useradd --create-home --shell /bin/bash "$user"
    passwd --delete "$user" >/dev/null
done
install -d /etc/systemd/system/getty@tty1.service.d
cat > /etc/systemd/system/getty@tty1.service.d/autologin.conf <<'EOF'
[Service]
ExecStart=
ExecStart=-/sbin/agetty --autologin alice --noclear %I $TERM
EOF
systemctl enable getty@tty1.service
# The serial console logs in as root, for `run-vm.sh --shell`.
install -d /etc/systemd/system/serial-getty@ttyS0.service.d
cat > /etc/systemd/system/serial-getty@ttyS0.service.d/autologin.conf <<'EOF'
[Service]
ExecStart=
ExecStart=-/sbin/agetty --autologin root --keep-baud 115200,57600,38400,9600 - $TERM
EOF

log "installing the test runner"
# The baked part only mounts the shares and hands over to the checkout's
# run-in-vm.sh, so changing the runner does not require a new image.
install -m 0755 /dev/stdin /usr/local/libexec/brb-systemtest-boot <<'EOF'
#!/bin/bash
set -euo pipefail
mkdir -p /srv/brb-src /srv/brb-results
mountpoint -q /srv/brb-src \
    || mount -t 9p -o trans=virtio,version=9p2000.L,ro,msize=512000 brb-src /srv/brb-src
mountpoint -q /srv/brb-results \
    || mount -t 9p -o trans=virtio,version=9p2000.L,msize=512000 brb-results /srv/brb-results
exec /srv/brb-src/tests/systemtests/vm/run-in-vm.sh
EOF
cat > /etc/systemd/system/brb-systemtest.service <<'EOF'
[Unit]
Description=btrfs-remote-backup system tests
ConditionKernelCommandLine=brb.systemtest=1
Wants=network-online.target
After=network-online.target ssh.service dbus.service polkit.service systemd-user-sessions.service getty@tty1.service

[Service]
Type=oneshot
ExecStart=/usr/local/libexec/brb-systemtest-boot
StandardOutput=journal+console
StandardError=journal+console
TimeoutStartSec=infinity

[Install]
WantedBy=multi-user.target
EOF
systemctl enable brb-systemtest.service

log "exporting kernel and initrd for direct boot"
# run-vm.sh boots these with -kernel/-initrd so that IT sets the kernel
# command line (brb.systemtest=1); the bootloader config never carries it.
kernel=$(uname -r)
install -m 0644 "/boot/vmlinuz-$kernel" "$OUT/vmlinuz"
install -m 0644 "/boot/initrd.img-$kernel" "$OUT/initrd.img"
# Keep root= and the console settings, drop the bootloader's own entries.
tr ' ' '\n' < /proc/cmdline | grep -Ev '^(BOOT_IMAGE=|initrd=|$)' | tr '\n' ' ' > "$OUT/cmdline"

log "disabling cloud-init for later boots"
touch /etc/cloud/cloud-init.disabled
apt_get clean
sync
echo ok > "$OUT/prepared"
log "done"
