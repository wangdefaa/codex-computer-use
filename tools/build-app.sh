#!/bin/bash
# Build CUA Console.app from app/ (Swift Package Manager; no Xcode project).
#
#   tools/build-app.sh                 -> app/build/CUA Console.app
#   tools/build-app.sh --install       -> also copy it to ~/Applications
#
# The bundle carries the whole skill folder (bin/cua.py, engine/, SKILL.md,
# reference/) under Contents/Resources/skill/codex-computer-use, as it is in the
# repository, and that copy is the engine the app runs: updating the app updates
# the engine. It never carries the OpenAI runtime; the app fetches that onto the
# Mac through the engine's own --fetch-vendor.
#
# The bundle is signed ad hoc, which is enough to run it on the Mac that built it.
# Handing it to someone else takes a Developer ID signature and notarization.
#
# macOS ties a permission (Screen Recording, for picture in picture) to the
# signature, and an ad hoc one changes with every build, so the permission has to be
# given again after each. CUA_SIGN_IDENTITY names a signing identity of yours to
# sign with instead (as `security find-identity -v -p codesigning` lists it); the
# permission then holds across builds.
set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
skill="$root/skill/codex-computer-use"
version="$(sed -n 's/^VERSION = "\(.*\)"$/\1/p' "$skill/engine/lib/config.py")"
bundle="$root/app/build/CUA Console.app"

swift build --package-path "$root/app" -c release
binary="$(swift build --package-path "$root/app" -c release --show-bin-path)/CUAConsole"

rm -rf "$bundle"
mkdir -p "$bundle/Contents/MacOS" "$bundle/Contents/Resources/skill"
cp "$binary" "$bundle/Contents/MacOS/CUAConsole"
sed "s/__VERSION__/${version:-0}/g" "$root/app/Resources/Info.plist" > "$bundle/Contents/Info.plist"

rsync -a --exclude .DS_Store --exclude __pycache__ --exclude vendor \
    "$skill" "$bundle/Contents/Resources/skill/"
# Scripts and documents only: a binary in there would be someone else's software.
if find "$bundle/Contents/Resources/skill" -type f -exec file {} + | grep -q "Mach-O"; then
    echo "refusing to bundle: the skill folder holds a binary" >&2
    exit 1
fi

# The icon is drawn by the app itself; a build without a window server skips it.
iconset="$(mktemp -d)/AppIcon.iconset"
if "$binary" --icon "$iconset" 2>/dev/null \
    && iconutil -c icns "$iconset" -o "$bundle/Contents/Resources/AppIcon.icns" 2>/dev/null; then
    :
else
    echo "note: no app icon was made; the bundle uses the generic one" >&2
fi
rm -rf "$(dirname "$iconset")"

codesign --force --sign "${CUA_SIGN_IDENTITY:--}" "$bundle"
echo "built $bundle (v${version:-0})"

if [ "${1:-}" = "--install" ]; then
    mkdir -p "$HOME/Applications"
    rm -rf "$HOME/Applications/CUA Console.app"
    cp -R "$bundle" "$HOME/Applications/"
    echo "installed $HOME/Applications/CUA Console.app"
fi
