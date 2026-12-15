#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later

# Builds the guest accessibility bridge daemon (guest/axbridge/idroid-axbridge.c) into
# build/guest-axbridge/idroid-axbridge, ad-hoc signed with guest/axbridge/entitlements.plist.
#
# On macOS, builds arm64e natively with the Xcode iOS SDK and codesign.
# On Linux, cross-compiles arm64 Mach-O using Android NDK LLVM clang + ld64.lld and
# signs with guest/axbridge/sign_entitlements.py.
set -eu
cd "$(dirname "$0")/.."
O=build/guest-axbridge
mkdir -p "$O"

if [ "$(uname -s)" = Darwin ] && command -v xcrun >/dev/null 2>&1; then
  xcrun -sdk iphoneos clang -arch arm64e -miphoneos-version-min=27.0 -O1 -g -Wall -Wextra \
    guest/axbridge/idroid-axbridge.c -lobjc -o "$O/idroid-axbridge"
  rm -rf "$O/idroid-axbridge.dSYM"
  codesign -f -s - --entitlements guest/axbridge/entitlements.plist "$O/idroid-axbridge"
  ls -l "$O/idroid-axbridge"
  exit 0
fi

SDK="${ANDROID_HOME:-$HOME/dev/env/android-sdk}"
NDK="${ANDROID_NDK:-$SDK/ndk/29.0.14206865}"
BIN="$NDK/toolchains/llvm/prebuilt/$(ls "$NDK/toolchains/llvm/prebuilt" | head -1)/bin"

cat > "$O/libSystem.tbd" <<'EOF'
--- !tapi-tbd
tbd-version:     4
targets:         [ arm64-ios ]
install-name:    '/usr/lib/libSystem.B.dylib'
exports:
  - targets:     [ arm64-ios ]
    symbols:
      - _dlopen
      - _dlsym
      - _dlerror
      - _malloc
      - _calloc
      - _realloc
      - _free
      - _strlen
      - _strcmp
      - _strncmp
      - _memcpy
      - _memset
      - _snprintf
      - _printf
      - _atoi
      - _open
      - _close
      - _read
      - _write
      - _unlink
      - _rename
      - _mkdir
      - _chmod
      - _access
      - _socket
      - _bind
      - _listen
      - _accept
      - _poll
      - _usleep
      - _gettimeofday
      - _signal
      - ___error
      - ___stack_chk_fail
      - ___stack_chk_guard
...
EOF

cat > "$O/libobjc.tbd" <<'EOF'
--- !tapi-tbd
tbd-version:     4
targets:         [ arm64-ios ]
install-name:    '/usr/lib/libobjc.A.dylib'
exports:
  - targets:     [ arm64-ios ]
    symbols:
      - _objc_getClass
      - _sel_registerName
      - _objc_msgSend
      - _objc_autoreleasePoolPush
      - _objc_autoreleasePoolPop
      - _class_getInstanceMethod
      - _class_getClassMethod
      - _object_getClass
      - _class_getName
...
EOF

"$BIN/clang" --target=arm64-apple-ios17.0 -DIDROID_CROSS_IOS -ffreestanding -fno-stack-protector -O1 -Wall -Wextra \
  -c guest/axbridge/idroid-axbridge.c -o "$O/idroid-axbridge.o"
"$BIN/ld64.lld" -arch arm64 -platform_version ios 17.0 17.0 -adhoc_codesign \
  -o "$O/idroid-axbridge" "$O/idroid-axbridge.o" "$O/libSystem.tbd" "$O/libobjc.tbd" -e _main
python3 guest/axbridge/sign_entitlements.py \
  "$O/idroid-axbridge" dev.idroid.axbridge guest/axbridge/entitlements.plist
ls -l "$O/idroid-axbridge"
