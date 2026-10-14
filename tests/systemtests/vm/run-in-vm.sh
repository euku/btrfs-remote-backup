#!/bin/bash
# Run the system tests INSIDE the test VM (started by brb-systemtest.service).
#
# Copies the read-only checkout into the VM, installs the product with the
# real install.sh, runs pytest and leaves JUnit XML, the pytest log, a journal
# export and the exit code in the results share.  Then powers the VM off.
#
# Kernel command line (set by run-vm.sh):
#   brb.tiers=s1,s2     tiers to run (default: s1,s2,s3,s4)
#   brb.pytest=<b64>    extra pytest arguments, base64 encoded (e.g. -k …)
#   brb.shell=1         do nothing; the VM stays up for interactive debugging
#   brb.prepare=gui     build the GUI layer of the image instead (run-vm.sh)
#   brb.mirror=URL      Debian mirror for that (BRB_VM_DEBIAN_MIRROR)

set -uo pipefail

SRC=/srv/brb-src
RESULTS=/srv/brb-results
WORK=/root/btrfs-remote-backup

cmdline_value() {
    tr ' ' '\n' < /proc/cmdline | sed -n "s/^$1=//p" | tail -n 1
}

finish() {
    local code=$1
    journalctl -b --no-pager -o short-iso-precise > "$RESULTS/journal.txt" 2>&1 || true
    journalctl -b --no-pager -o export > "$RESULTS/journal.export" 2>&1 || true
    echo "$code" > "$RESULTS/exit-code"
    sync
    echo ">> system tests finished with exit code $code"
    systemctl --no-block poweroff
    exit 0
}

if [[ "$(cmdline_value brb.prepare)" == gui ]]; then
    echo ">> building the GUI layer of the test image"
    mirror=$(cmdline_value brb.mirror)
    if [[ -n "$mirror" ]]; then
        sed -i -E "s#https?://deb.debian.org#${mirror}#" /etc/apt/sources.list.d/debian.sources
    fi
    status=0
    bash "$SRC/tests/systemtests/vm/prepare-gui.sh" || status=$?
    echo "$status" > "$RESULTS/prepare-exit"
    sync
    systemctl --no-block poweroff
    exit 0
fi

if [[ "$(cmdline_value brb.shell)" == 1 ]]; then
    echo ">> brb.shell=1: not running tests; log in on the serial console"
    exit 0
fi

tiers=$(cmdline_value brb.tiers)
tiers=${tiers:-s1,s2,s3,s4}
extra=()
if [[ -n "$(cmdline_value brb.pytest)" ]]; then
    read -r -a extra <<< "$(cmdline_value brb.pytest | base64 -d)"
fi

echo ">> copying the checkout into the VM"
rm -rf "$WORK"
mkdir -p "$WORK"
rsync -a --exclude=/build --exclude=/.venv --exclude=/.git \
    --exclude=__pycache__ --exclude='*.egg-info' "$SRC/" "$WORK/" || finish 5
cd "$WORK" || finish 5

echo ">> installing the product with install.sh"
./install.sh > "$RESULTS/install.log" 2>&1 || { cat "$RESULTS/install.log"; finish 5; }
tail -n 5 "$RESULTS/install.log"

paths=()
for tier in ${tiers//,/ }; do
    case "$tier" in
        s1) paths+=(tests/systemtests/s1_btrfs) ;;
        s2) paths+=(tests/systemtests/s2_remote) ;;
        s3) paths+=(tests/systemtests/s3_service) ;;
        s4) paths+=(tests/systemtests/s4_restore) ;;
        s5) paths+=(tests/systemtests/s5_gui) ;;
        *) echo "unknown tier: $tier"; finish 5 ;;
    esac
done

echo ">> running pytest on ${paths[*]}"
# /tmp is a tmpfs in Debian 13: loopback images there would live in RAM, so
# pytest's temporary directories go to the disk (SYSTEM-TESTS.md §4).
python3 -m pytest -m systemtest -p no:cacheprovider \
    --rootdir "$WORK" -c "$WORK/pyproject.toml" \
    --basetemp=/var/tmp/brb-systemtest \
    --junit-xml="$RESULTS/junit.xml" \
    -o addopts="" -v -rA \
    "${extra[@]}" "${paths[@]}" 2>&1 | tee "$RESULTS/pytest.log"
finish "${PIPESTATUS[0]}"
