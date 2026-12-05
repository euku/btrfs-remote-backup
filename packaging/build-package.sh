#!/bin/bash
# Build a .deb or .rpm from the current source tree using fpm.
#
#   ./packaging/build-package.sh deb
#   ./packaging/build-package.sh rpm
#   ./packaging/build-package.sh all
#
# Requires: fpm (gem install fpm), python3-pip. Output lands in dist/.

set -euo pipefail

cd "$(dirname "$0")/.."

VERSION=$(python3 -c "import tomllib,pathlib; \
print(tomllib.loads(pathlib.Path('pyproject.toml').read_text())['project']['version'])")
NAME="btrfs-remote-backup"
OUTDIR="dist"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

die() { echo "error: $*" >&2; exit 1; }
command -v fpm >/dev/null || die "fpm is required: gem install --no-document fpm"

echo ">> Staging $NAME $VERSION"

# Python package into /usr/lib/<name>, with entry points generated below.
python3 -m pip install --quiet --root "$STAGE" --prefix /usr .

# i18n
python3 po/compile_mo.py 2>/dev/null || true
for mo in po/*/LC_MESSAGES/btrfs-remote-backup.mo; do
    if [[ -f "$mo" ]]; then
        lang=$(echo "$mo" | cut -d/ -f2)
        install -Dm644 "$mo" "$STAGE/usr/share/locale/$lang/LC_MESSAGES/btrfs-remote-backup.mo"
    fi
done

# Data files.
install -Dm644 data/systemd/btrfs-remote-backup-daemon.service \
    "$STAGE/usr/lib/systemd/system/btrfs-remote-backup-daemon.service"
install -Dm644 data/systemd/btrfs-remote-backup.service \
    "$STAGE/usr/lib/systemd/system/btrfs-remote-backup.service"
install -Dm644 data/systemd/btrfs-remote-backup.timer \
    "$STAGE/usr/lib/systemd/system/btrfs-remote-backup.timer"
install -Dm644 data/dbus/io.github.euku.BtrfsRemoteBackup1.conf \
    "$STAGE/usr/share/dbus-1/system.d/io.github.euku.BtrfsRemoteBackup1.conf"
install -Dm644 data/polkit/io.github.euku.btrfsremotebackup.policy \
    "$STAGE/usr/share/polkit-1/actions/io.github.euku.btrfsremotebackup.policy"
install -Dm644 data/applications/io.github.euku.BtrfsRemoteBackup.desktop \
    "$STAGE/usr/share/applications/io.github.euku.BtrfsRemoteBackup.desktop"
install -Dm644 data/applications/io.github.euku.BtrfsRemoteBackup.desktop \
    "$STAGE/etc/xdg/autostart/io.github.euku.BtrfsRemoteBackup.desktop"
install -Dm644 data/notifyrc/btrfs-remote-backup.notifyrc \
    "$STAGE/usr/share/knotifications6/btrfs-remote-backup.notifyrc"
install -Dm644 data/servicemenus/btrfs-remote-backup-restore.desktop \
    "$STAGE/usr/share/kservices5/ServiceMenus/btrfs-remote-backup-restore.desktop"
install -Dm644 data/servicemenus/btrfs-remote-backup-restore.desktop \
    "$STAGE/usr/share/kio/servicemenus/btrfs-remote-backup-restore.desktop"

mkdir -p "$STAGE/usr/share/plasma/plasmoids/io.github.euku.btrfsremotebackup"
cp -r data/plasma/plasmoids/io.github.euku.btrfsremotebackup/* \
    "$STAGE/usr/share/plasma/plasmoids/io.github.euku.btrfsremotebackup/"

install -Dm644 data/config/config.example.toml \
    "$STAGE/usr/share/doc/$NAME/config.example.toml"
install -Dm755 remote/btrfs-remote-backup-helper \
    "$STAGE/usr/share/$NAME/btrfs-remote-backup-helper"
install -Dm755 remote/setup-remote.sh \
    "$STAGE/usr/share/$NAME/setup-remote.sh"
install -Dm755 remote/uninstall-remote.sh \
    "$STAGE/usr/share/$NAME/uninstall-remote.sh"
install -Dm644 README.md "$STAGE/usr/share/doc/$NAME/README.md"
install -Dm644 LICENSE "$STAGE/usr/share/doc/$NAME/LICENSE"

mkdir -p "$STAGE/var/lib/$NAME"

# Post-install: create the config from the example on first install only.
cat > "$STAGE/../postinstall.sh" <<'EOS'
#!/bin/sh
set -e
if [ ! -f /etc/btrfs-remote-backup/config.toml ]; then
    mkdir -p /etc/btrfs-remote-backup
    cp /usr/share/doc/btrfs-remote-backup/config.example.toml \
       /etc/btrfs-remote-backup/config.toml
    chmod 640 /etc/btrfs-remote-backup/config.toml
    echo "Edit /etc/btrfs-remote-backup/config.toml, then run:"
    echo "  btrfs-remote-backup check"
fi
# Written by the hardened daemon (SetRetention, SetSchedule); its unit can
# only allow write access to directories that exist when it starts.
mkdir -p /etc/btrfs-remote-backup /etc/systemd/system/btrfs-remote-backup.timer.d
# Earlier development versions used the org.btrfs.* namespace.  The package
# manager drops their files below /usr, but leaves these two behind under
# /etc (the autostart entry is a config file), which would start the tray
# twice and keep a stale D-Bus policy.
rm -f /etc/xdg/autostart/org.btrfs.RemoteBackup.desktop \
      /etc/dbus-1/system.d/org.btrfs.RemoteBackup1.conf
systemctl daemon-reload >/dev/null 2>&1 || true
EOS
chmod +x "$STAGE/../postinstall.sh"

cat > "$STAGE/../preremove.sh" <<'EOS'
#!/bin/sh
set -e
systemctl disable --now btrfs-remote-backup.timer >/dev/null 2>&1 || true
systemctl disable --now btrfs-remote-backup-daemon.service >/dev/null 2>&1 || true
EOS
chmod +x "$STAGE/../preremove.sh"

mkdir -p "$OUTDIR"

build() {
    local type=$1; shift
    echo ">> Building .$type"
    fpm -s dir -t "$type" \
        --name "$NAME" \
        --version "$VERSION" \
        --description "Incremental Btrfs backups to a remote or attached Btrfs disk" \
        --url "https://github.com/euku/btrfs-remote-backup" \
        --maintainer "euku" \
        --license "MIT" \
        --architecture all \
        --after-install "$STAGE/../postinstall.sh" \
        --before-remove "$STAGE/../preremove.sh" \
        --config-files /etc/xdg/autostart/io.github.euku.BtrfsRemoteBackup.desktop \
        --package "$OUTDIR/" \
        --force \
        "$@" \
        -C "$STAGE" .
}

case "${1:-all}" in
    deb) build deb --depends python3 --depends 'python3-dbus-fast | python3-pip' \
                   --depends btrfs-progs --depends openssh-client ;;
    rpm) build rpm --depends python3 --depends btrfs-progs --depends openssh-clients ;;
    all)
        build deb --depends python3 --depends btrfs-progs --depends openssh-client
        build rpm --depends python3 --depends btrfs-progs --depends openssh-clients
        ;;
    *) die "usage: $0 [deb|rpm|all]" ;;
esac

echo
echo "Built:"
ls -1 "$OUTDIR"/*.deb "$OUTDIR"/*.rpm 2>/dev/null || true
