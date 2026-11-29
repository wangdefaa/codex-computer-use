#!/bin/bash
# Build CUA Console.app from app/ (Swift Package Manager; no Xcode project).
#
#   tools/build-app.sh                 -> app/build/CUA Console.app
#   tools/build-app.sh --install       -> also copy it to ~/Applications
#
# The bundle carries two binaries built from app/ under Contents/MacOS:
# `CUAConsole` and the `cua` engine. It also carries the text-only skill folder
# (bin/cua, SKILL.md, reference/) under Contents/Resources/skill/codex-computer-use,
# as it is in the repository, whose launcher runs this bundle's own `cua`.
# Updating the app updates the engine. It never carries the OpenAI runtime; the
# app fetches that onto the Mac through CUAEngine (or `cua --fetch-vendor`).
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
config="$root/app/Sources/CUAEngine/Config.swift"
version="$( [ -f "$config" ] && sed -n 's/^[[:space:]]*public static let version = "\([^"]*\)"[[:space:]]*$/\1/p' "$config" | head -n 1 || true )"
if [ -z "$version" ]; then
    echo "refusing to bundle: could not read Config.version from $config" >&2
    exit 1
fi
bundle="$root/app/build/CUA Console.app"

swift build --package-path "$root/app" -c release
bin_dir="$(swift build --package-path "$root/app" -c release --show-bin-path)"
binary="$bin_dir/CUAConsole"
engine="$bin_dir/cua"

rm -rf "$bundle"
mkdir -p "$bundle/Contents/MacOS" "$bundle/Contents/Resources/skill"
cp "$binary" "$bundle/Contents/MacOS/CUAConsole"
cp "$engine" "$bundle/Contents/MacOS/cua"
sed "s/__VERSION__/$version/g" "$root/app/Resources/Info.plist" > "$bundle/Contents/Info.plist"

macos_entries="$(cd "$bundle/Contents/MacOS" && find . -mindepth 1 | LC_ALL=C sort)"
if [ "$macos_entries" != "$(printf './CUAConsole\n./cua')" ]; then
    echo "refusing to bundle: Contents/MacOS must hold only CUAConsole and cua" >&2
    exit 1
fi

rsync -a --exclude .DS_Store --exclude __pycache__ --exclude vendor \
    "$skill" "$bundle/Contents/Resources/skill/"
# The skill folder is text; the only binaries in the bundle are the two this build made.
if find "$bundle/Contents/Resources/skill" -type f -exec file {} + | grep "Mach-O" >/dev/null; then
    echo "refusing to bundle: the skill folder is text; the only binaries in the bundle are the two this build made" >&2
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

identity="${CUA_SIGN_IDENTITY:--}"
codesign --force --sign "$identity" "$bundle/Contents/MacOS/cua"
codesign --force --sign "$identity" "$bundle"
codesign --verify --deep --strict "$bundle"
echo "built $bundle (v$version)"

if [ "${1:-}" = "--install" ]; then
    mkdir -p "$HOME/Applications"
    rm -rf "$HOME/Applications/CUA Console.app"
    cp -R "$bundle" "$HOME/Applications/"
    echo "installed $HOME/Applications/CUA Console.app"
fi
