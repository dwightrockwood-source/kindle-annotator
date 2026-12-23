#!/bin/bash
# Build + sign Kindle Annotator WITHOUT changing macOS permissions.
# Permissions (Accessibility, Screen Recording...) are tied to the bundle id AND the designated requirement:
#     designated => identifier "local.kindle-annotator"
# Keep the bundle id, keep this exact -r line, keep the install path ~/Applications. Never use rm -rf (Trash instead).
# Usage: ./build_kindle_annotator.sh [VENV_PYTHON]   -> builds into /tmp/kindle-annotator-build/<timestamp>/dist (does NOT install)
set -e
cd "$(dirname "$0")"
PY="${1:-python3}"   # a Python with py2app installed (see README)
# Build outside ~/Desktop: iCloud adds Finder xattrs there, which makes codesign refuse to sign.
OUT="${BUILD_ROOT:-/tmp/kindle-annotator-build}/$(date +%Y%m%d-%H%M%S)"
mkdir -p "$OUT/trash"
"$PY" setup.py py2app --dist-dir "$OUT/dist" --bdist-base "$OUT/build" >"$OUT/build.log" 2>&1 || true
APP="$OUT/dist/Kindle Annotator.app"
[ -d "$APP" ] || { echo "build failed, see $OUT/build.log"; exit 1; }
# Tcl/Tk are not needed (moved aside, not deleted)
for f in Tcl Tk; do [ -e "$APP/Contents/Frameworks/$f.framework" ] && mv "$APP/Contents/Frameworks/$f.framework" "$OUT/trash/"; done
xattr -cr "$APP" 2>/dev/null || true
find "$APP/Contents" -type f \( -name "*.so" -o -name "*.dylib" \) -print0 | xargs -0 -n1 codesign --force --sign - 2>/dev/null
for fw in "$APP"/Contents/Frameworks/*.framework; do [ -e "$fw" ] && codesign --force --sign - "$fw"; done
codesign --force --sign - "$APP/Contents/MacOS/python"
codesign --force --sign - -r='designated => identifier "local.kindle-annotator"' "$APP"
codesign --verify --deep --strict "$APP" || { echo "SIGNATURE INVALID"; exit 1; }
echo "BUILT: $APP"
codesign -d -r- "$APP" 2>&1 | grep designated
