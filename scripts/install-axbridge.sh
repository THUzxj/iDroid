#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later

# Puts the guest accessibility bridge (built by scripts/build-axbridge.sh) into the root on
# the device at /usr/libexec/idroid-axbridge (IDROID_TARGET as for scripts/device.sh).
set -eu
cd "$(dirname "$0")/.."
. scripts/device.sh
B=build/guest-axbridge/idroid-axbridge
if [ ! -f "$B" ]; then
  echo "no axbridge: scripts/build-axbridge.sh has not run" >&2
  exit 1
fi
HOME_DIR="$D"
if [ "${IDROID_TARGET:-shell}" = app ]; then
  DEV=$(dsh "tr -d '\r\n ' < $D/device 2>/dev/null || true")
  case "$DEV" in
    iPad14,1) HOME_DIR="$D/pad" ;;
    Watch7,1) HOME_DIR="$D/watch" ;;
    MacBookAir10,1) HOME_DIR="$D/mac" ;;
  esac
fi
dsh "mkdir -p $HOME_DIR/root/usr/libexec"
dput "$B" "$HOME_DIR/root/usr/libexec/idroid-axbridge"
