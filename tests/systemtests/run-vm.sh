#!/bin/bash
# Host-side launcher of the system tests (tests/SYSTEM-TESTS.md).
#
#   tests/systemtests/run-vm.sh                 run S1–S4 in a fresh VM
#   tests/systemtests/run-vm.sh s1 s2           selected tiers
#   tests/systemtests/run-vm.sh --gui           S1–S5 (larger image)
#   tests/systemtests/run-vm.sh -k uuid s1      extra pytest arguments
#   tests/systemtests/run-vm.sh --shell         boot the VM interactively
#
# Runs as the invoking user and never calls sudo.  Everything it writes lives
# below build/systemtest/: the pinned base image, the prepared test image, the
# throwaway overlay of each run and the results.  The checkout is shared
# read-only; the tests themselves only ever run inside the VM.

set -euo pipefail

HERE=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
REPO=$(CDPATH='' cd -- "$HERE/../.." && pwd)
BUILD="$REPO/build/systemtest"
CACHE="$BUILD/cache"
RESULTS="$BUILD/results"

MEMORY=${BRB_VM_MEMORY:-4096}
CPUS=${BRB_VM_CPUS:-4}
TIMEOUT=${BRB_VM_TIMEOUT:-3600}
DISK_SIZE=${BRB_VM_DISK:-24G}
# Debian mirror for preparing the image, e.g. http://ftp.de.debian.org: only
# where packages come from, not what goes in, so not part of the cache keys.
MIRROR=${BRB_VM_DEBIAN_MIRROR:-}
[[ -z "$MIRROR" || "$MIRROR" =~ ^https?://[A-Za-z0-9.:/_-]+$ ]] \
    || { echo "run-vm.sh: invalid BRB_VM_DEBIAN_MIRROR: $MIRROR" >&2; exit 2; }

die() { echo "run-vm.sh: $*" >&2; exit 2; }

usage() {
    sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'
}

tiers=()
pytest_args=()
gui=0
shell=0
tcg=0
while [[ $# -gt 0 ]]; do
    case "$1" in
        s1|s2|s3|s4|s5) tiers+=("$1"); shift ;;
        --gui) gui=1; shift ;;
        --shell) shell=1; shift ;;
        --tcg) tcg=1; shift ;;  # no KVM: emulate (very slow), explicit opt-in only
        -k|-x|--lf|--maxfail=*|-vv|--tb=*)
            if [[ "$1" == -k ]]; then
                [[ $# -ge 2 ]] || die "-k requires an expression"
                pytest_args+=("-k" "$2"); shift 2
            else
                pytest_args+=("$1"); shift
            fi
            ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; die "unknown argument: $1" ;;
    esac
done
if [[ ${#tiers[@]} -eq 0 ]]; then
    tiers=(s1 s2 s3 s4)
    [[ $gui == 1 ]] && tiers+=(s5)
fi
for tier in "${tiers[@]}"; do
    [[ "$tier" == s5 ]] && gui=1
done

# ---- prerequisites (checked, never installed) ------------------------------
missing=()
for tool in qemu-system-x86_64 qemu-img mkfs.vfat mcopy curl sha512sum base64 timeout; do
    command -v "$tool" >/dev/null 2>&1 || missing+=("$tool")
done
if [[ ${#missing[@]} -gt 0 ]]; then
    die "missing host tools: ${missing[*]}
  Debian/Ubuntu: sudo apt-get install qemu-system-x86 qemu-utils dosfstools mtools curl
  (a one-time provisioning step; this script never installs anything)"
fi
accel=(-accel kvm -cpu host)
if [[ $tcg == 1 ]]; then
    accel=(-accel tcg -cpu max)
elif [[ ! -r /dev/kvm || ! -w /dev/kvm ]]; then
    die "/dev/kvm is not usable by $(id -un)
  Add yourself to the kvm group (sudo usermod -aG kvm $(id -un), then log in again),
  or pass --tcg to emulate without KVM (much slower)."
fi

mkdir -p "$CACHE" "$RESULTS"

# ---- base image ------------------------------------------------------------
# shellcheck source=vm/image.conf
. "$HERE/vm/image.conf"
base="$CACHE/$BASE_IMAGE_NAME"
if [[ ! -f "$base" ]]; then
    echo ">> downloading $BASE_IMAGE_URL"
    curl -fsSL --retry 3 -o "$base.part" "$BASE_IMAGE_URL"
    echo "$BASE_IMAGE_SHA512  $base.part" | sha512sum -c --quiet - \
        || { rm -f "$base.part"; die "checksum mismatch for $BASE_IMAGE_NAME"; }
    mv "$base.part" "$base"
fi

# ---- prepared image ----------------------------------------------------------
# Keyed on everything that goes into it, so a changed package list or base
# image builds a new one, and CI can cache on the same files.
key=$(cat "$HERE/vm/image.conf" "$HERE/vm/prepare.sh" | sha512sum | cut -c1-16)
prepared_dir="$CACHE/prepared-base-$key"
prepared="$prepared_dir/disk.qcow2"

qemu_common() {
    printf '%s\n' -machine q35 "${accel[@]}" -m "$MEMORY" -smp "$CPUS" \
        -nodefaults -no-reboot -display none -vga std \
        -device virtio-rng-pci \
        -netdev user,id=net0 -device virtio-net-pci,netdev=net0 \
        -virtfs "local,path=$REPO,mount_tag=brb-src,security_model=none,readonly=on,id=src"
}

if [[ ! -f "$prepared_dir/prepared" ]]; then
    echo ">> preparing the test image (once per configuration)"
    rm -rf "$prepared_dir"
    mkdir -p "$prepared_dir/out"
    qemu-img create -q -f qcow2 -F qcow2 -b "../$BASE_IMAGE_NAME" "$prepared" "$DISK_SIZE"

    # cloud-init NoCloud seed: a FAT image labelled CIDATA (no root needed).
    seed="$prepared_dir/seed.img"
    seed_dir="$prepared_dir/seed"
    mkdir -p "$seed_dir"
    printf 'instance-id: brb-systemtest-%s\nlocal-hostname: brb-systemtest\n' "$key" \
        > "$seed_dir/meta-data"
    cat > "$seed_dir/user-data" <<EOF
#cloud-config
package_update: false
package_upgrade: false
runcmd:
  - [sh, -c, "test -z '$MIRROR' || sed -i -E 's#https?://deb.debian.org#${MIRROR%/}#' /etc/apt/sources.list.d/debian.sources"]
  - [mkdir, -p, /srv/brb-src, /srv/brb-prepare]
  - [mount, -t, 9p, -o, "trans=virtio,version=9p2000.L,ro,msize=512000", brb-src, /srv/brb-src]
  - [mount, -t, 9p, -o, "trans=virtio,version=9p2000.L,msize=512000", brb-out, /srv/brb-prepare]
  - [sh, -c, "bash /srv/brb-src/tests/systemtests/vm/prepare.sh /srv/brb-prepare > /dev/console 2>&1; echo \$? > /srv/brb-prepare/prepare-exit; sync"]
  - [systemctl, poweroff]
EOF
    truncate -s 4M "$seed"
    mkfs.vfat -n CIDATA "$seed" >/dev/null
    mcopy -i "$seed" "$seed_dir/meta-data" "$seed_dir/user-data" ::

    mapfile -t common < <(qemu_common)
    timeout --foreground 3600 qemu-system-x86_64 "${common[@]}" \
        -drive "file=$prepared,if=virtio,format=qcow2" \
        -drive "file=$seed,if=virtio,format=raw,readonly=on" \
        -virtfs "local,path=$prepared_dir/out,mount_tag=brb-out,security_model=none,id=out" \
        -serial "file:$prepared_dir/console.log" \
        || die "preparing the image failed; see $prepared_dir/console.log"
    if [[ "$(cat "$prepared_dir/out/prepare-exit" 2>/dev/null)" != 0 \
          || ! -f "$prepared_dir/out/prepared" ]]; then
        tail -n 40 "$prepared_dir/console.log" >&2 || true
        die "preparing the image failed; see $prepared_dir/console.log"
    fi
    mv "$prepared_dir/out/vmlinuz" "$prepared_dir/out/initrd.img" "$prepared_dir/out/cmdline" \
        "$prepared_dir/"
    touch "$prepared_dir/prepared"
    rm -rf "$seed_dir" "$seed" "$prepared_dir/out"
fi
# Images of older configurations are of no further use (and are GBs).
for stale in "$CACHE"/prepared-base-*; do
    [[ "$stale" == "$prepared_dir" ]] || rm -rf "$stale"
done

kernel=(-kernel "$prepared_dir/vmlinuz" -initrd "$prepared_dir/initrd.img")
base_append="$(cat "$prepared_dir/cmdline") brb.systemtest=1"

# ---- GUI layer (S5) ----------------------------------------------------------
# Plasma and Xvfb on top of the prepared image, so either can change without
# rebuilding the other.
if [[ $gui == 1 ]]; then
    gui_key=$( { echo "$key"; cat "$HERE/vm/prepare-gui.sh"; } | sha512sum | cut -c1-16)
    gui_dir="$CACHE/prepared-gui-$gui_key"
    if [[ ! -f "$gui_dir/prepared" ]]; then
        echo ">> preparing the GUI layer of the test image (once per configuration)"
        rm -rf "$gui_dir"
        mkdir -p "$gui_dir/out"
        qemu-img create -q -f qcow2 -F qcow2 -b "../$(basename "$prepared_dir")/disk.qcow2" \
            "$gui_dir/disk.qcow2"
        mapfile -t common < <(qemu_common)
        timeout --foreground 3600 qemu-system-x86_64 "${common[@]}" "${kernel[@]}" \
            -append "$base_append brb.prepare=gui${MIRROR:+ brb.mirror=${MIRROR%/}}" \
            -drive "file=$gui_dir/disk.qcow2,if=virtio,format=qcow2" \
            -virtfs "local,path=$gui_dir/out,mount_tag=brb-results,security_model=none,id=out" \
            -serial "file:$gui_dir/console.log" \
            || die "preparing the GUI layer failed; see $gui_dir/console.log"
        if [[ "$(cat "$gui_dir/out/prepare-exit" 2>/dev/null)" != 0 ]]; then
            tail -n 40 "$gui_dir/console.log" >&2 || true
            die "preparing the GUI layer failed; see $gui_dir/console.log"
        fi
        rm -rf "$gui_dir/out"
        touch "$gui_dir/prepared"
    fi
    for stale in "$CACHE"/prepared-gui-*; do
        [[ "$stale" == "$gui_dir" ]] || rm -rf "$stale"
    done
    prepared="$gui_dir/disk.qcow2"
fi

# ---- one run ---------------------------------------------------------------
run_dir="$BUILD/run"
rm -rf "$run_dir" "$RESULTS"
mkdir -p "$run_dir" "$RESULTS"
overlay="$run_dir/disk.qcow2"
qemu-img create -q -f qcow2 -F qcow2 -b "$prepared" "$overlay"

append="$base_append"
append+=" brb.tiers=$(IFS=,; echo "${tiers[*]}")"
if [[ ${#pytest_args[@]} -gt 0 ]]; then
    append+=" brb.pytest=$(printf '%s ' "${pytest_args[@]}" | base64 -w0)"
fi
[[ $shell == 1 ]] && append+=" brb.shell=1"

mapfile -t common < <(qemu_common)
vm=(qemu-system-x86_64 "${common[@]}"
    "${kernel[@]}" -append "$append"
    -drive "file=$overlay,if=virtio,format=qcow2"
    -virtfs "local,path=$RESULTS,mount_tag=brb-results,security_model=none,id=results")

if [[ $shell == 1 ]]; then
    echo ">> interactive VM: serial console on this terminal (exit QEMU with Ctrl-A x)"
    "${vm[@]}" -serial mon:stdio
    exit 0
fi

echo ">> booting the test VM (tiers: ${tiers[*]}); console log: $RESULTS/console.log"
status=0
timeout --foreground "$TIMEOUT" "${vm[@]}" \
    -chardev "stdio,id=console,logfile=$RESULTS/console.log,signal=off" \
    -serial chardev:console < /dev/null || status=$?
rm -rf "$run_dir"
if [[ $status -eq 124 ]]; then
    die "the VM did not finish within ${TIMEOUT}s; see $RESULTS/console.log"
fi
if [[ ! -f "$RESULTS/exit-code" ]]; then
    die "the VM stopped without a test result (qemu exit $status); see $RESULTS/console.log"
fi
code=$(cat "$RESULTS/exit-code")
echo ">> results in $RESULTS (junit.xml, pytest.log, journal.txt); pytest exit code $code"
exit "$code"
