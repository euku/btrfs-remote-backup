#!/bin/bash
# Add what S5 needs to the system-test image: an Xvfb display, Plasma (a
# real StatusNotifierWatcher and notification server), its Qt platform theme
# (without it Qt's icon theme is hicolor and Breeze icon names do not resolve)
# and the Breeze icons.
#
# Runs once, as root, INSIDE the VM, on a layer on top of the prepared base
# image (run-vm.sh --gui).  Never run it on a real machine.

set -euo pipefail

export DEBIAN_FRONTEND=noninteractive
apt_get() { apt-get -o DPkg::Lock::Timeout=600 "$@"; }
echo ">> prepare-gui: installing packages"
apt_get update -qq
apt_get install -y -qq --no-install-recommends \
    xvfb xauth x11-utils dbus-x11 imagemagick \
    plasma-workspace kded6 plasma-integration breeze-icon-theme
apt_get clean
sync
echo ">> prepare-gui: done"
