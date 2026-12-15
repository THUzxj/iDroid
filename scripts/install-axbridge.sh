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
dsh "mkdir -p $D/root/usr/libexec"
dput "$B" "$D/root/usr/libexec/idroid-axbridge"
