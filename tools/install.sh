#!/bin/sh
# Installs CUA Console from this project's GitHub Releases, from the terminal:
#
#   curl -fsSL https://github.com/wangdefaa/codex-computer-use/releases/latest/download/install.sh | sh
#   curl -fsSL … | sh -s -- v1.0.0        that release instead of the latest
#
# Why the terminal: a browser marks what it downloads as quarantined, and macOS then
# refuses an app that is not notarized until the mark is taken off by hand. curl
# leaves no mark, so the app opens.
#
# Where it goes: over the copy the skill's launcher would run, which is the one in
# ~/Applications when there is one, and /Applications otherwise (~/Applications when
# that cannot be written). CUA_INSTALL_DIR names another folder.
#
# The copy that was there is replaced whole, and only after the download matched the
# release's SHA-256 and unpacked into an app. That catches a download cut short. The
# sum comes from where the archive does, so it says nothing about who made either.
#
# CUA_INSTALL_FROM stands in for the address of the releases (the tests use file://).
set -eu

usage() {
    echo "usage: install.sh [vX.Y.Z]" >&2
    exit 2
}

# Every way out before the new copy is in place leaves the installed one, and says so.
stop() {
    printf '%s\n' "install: $1; $into/$app is as it was" >&2
    exit 1
}

fetch() {
    case "$1" in
        https://*) curl -fsSL --proto '=https' --proto-redir '=https' -o "$2" "$1" ;;
        *)         curl -fsSL -o "$2" "$1" ;;
    esac
}

# A folder as the system names it: no link on the way, no trailing slash.
physical() {
    (CDPATH= cd -P -- "$1" 2>/dev/null && pwd -P)
}

# On every way out. Stopped between the two moves of the swap, the copy that was
# installed goes back; it is deleted only once the new one stands in its place.
cleanup() {
    [ -z "$work" ] || rm -rf "$work"
    [ -n "$stage" ] || return 0
    if [ -e "$stage/old" ] || [ -L "$stage/old" ]; then
        if [ ! -e "$into/$app" ] && [ ! -L "$into/$app" ]; then
            if ! mv "$stage/old" "$into/$app"; then
                printf '%s\n' "install: the copy that was installed is now $stage/old" >&2
                return 0
            fi
        fi
    fi
    rm -rf "$stage"
}

# All of it in one function, called on the last line: a script that arrives cut
# short runs nothing.
main() {
    app="CUA Console.app"
    archive="CUA-Console.zip"
    releases="${CUA_INSTALL_FROM:-https://github.com/wangdefaa/codex-computer-use/releases}"
    work=""
    stage=""

    [ $# -le 1 ] || usage
    release="${1:-latest}"
    case "$release" in
        latest)
            from="$releases/latest/download" ;;
        v[0-9]*)
            # It goes into an address.
            case "${release#v}" in
                *[!0-9.]*) usage ;;
            esac
            from="$releases/download/$release" ;;
        *)
            usage ;;
    esac

    if [ "$(uname -s)" != Darwin ] || [ "$(sysctl -n hw.optional.arm64 2>/dev/null || true)" != 1 ]; then
        echo "install: CUA Console runs on Apple Silicon Macs only" >&2
        exit 1
    fi

    home="${HOME:-}"
    if [ -n "${CUA_INSTALL_DIR:-}" ]; then
        into="$CUA_INSTALL_DIR"
    elif [ -n "$home" ] && { [ -e "$home/Applications/$app" ] || [ -L "$home/Applications/$app" ]; }; then
        into="$home/Applications"
    elif [ -w /Applications ] || [ -z "$home" ]; then
        into="/Applications"
    else
        into="$home/Applications"
    fi
    while :; do
        case "$into" in
            ?*/) into="${into%/}" ;;
            *)   break ;;
        esac
    done
    case "$into" in
        *.app)
            echo "install: CUA_INSTALL_DIR is the folder the app goes into, not the app" >&2
            exit 2 ;;
    esac

    # ps has the path a running app was started from, one a line: that may be the
    # folder as it was given here or as the system names it.
    given="$into"
    if real="$(physical "$into")" && [ -n "$real" ]; then
        into="$real"
    fi
    if ps -axo comm= | grep -Fxq -e "$into/$app/Contents/MacOS/CUAConsole" \
                                 -e "$given/$app/Contents/MacOS/CUAConsole"; then
        stop "quit CUA Console first"
    fi

    trap cleanup EXIT
    trap 'exit 1' HUP INT TERM
    # Named in full: macOS's mktemp does not look at TMPDIR by itself.
    work="$(mktemp -d "${TMPDIR:-/tmp}/cua-install.XXXXXX")"

    fetch "$from/$archive" "$work/$archive" || stop "could not download $from/$archive"
    fetch "$from/$archive.sha256" "$work/$archive.sha256" || stop "could not download $from/$archive.sha256"
    wanted="$(sed -n '1s/^\([0-9a-fA-F]\{64\}\)\([[:space:]].*\)\{0,1\}$/\1/p' "$work/$archive.sha256" | tr 'A-F' 'a-f')"
    # From standard input: given a name with a backslash in it, shasum escapes its answer.
    actual="$(shasum -a 256 < "$work/$archive" | sed 's/[[:space:]].*$//')"
    if [ -z "$wanted" ] || [ "$wanted" != "$actual" ]; then
        stop "the download does not match its SHA-256"
    fi

    ditto -x -k "$work/$archive" "$work/unpacked" || stop "could not unpack the download"
    new="$work/unpacked/$app"
    if [ -L "$new" ] || [ ! -f "$new/Contents/Info.plist" ] \
        || [ ! -x "$new/Contents/MacOS/CUAConsole" ] || [ ! -x "$new/Contents/MacOS/cua" ]; then
        stop "the download does not hold $app"
    fi

    # Brought next to where it goes first, so that the swap is two renames inside one
    # folder: neither is a copy, and neither can be left half done.
    mkdir -p "$into" || stop "could not make $into"
    if real="$(physical "$into")" && [ -n "$real" ]; then
        into="$real"
    fi
    stage="$(mktemp -d "$into/.cua-install.XXXXXX")" || stop "could not write in $into"
    mv "$new" "$stage/new" || stop "could not bring the app into $into"
    if [ -e "$into/$app" ] || [ -L "$into/$app" ]; then
        mv "$into/$app" "$stage/old" || stop "could not move the installed copy aside"
    fi
    mv "$stage/new" "$into/$app" || stop "could not put the app in place"

    version="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$into/$app/Contents/Info.plist" 2>/dev/null || true)"
    printf '%s\n' "installed $into/$app${version:+ (v$version)}"

    # A listener started from the copy that was there goes on being that engine.
    if ps -axo command= | LISTENER="$into/$app/Contents/MacOS/cua --http" \
            awk 'index($0, ENVIRON["LISTENER"]) == 1 { found = 1 } END { exit !found }'; then
        printf '%s\n' "HTTP access is still served by the engine that was replaced. To restart it:" \
            "  \"$into/$app/Contents/MacOS/cua\" --install-http"
    fi
}

{ main "$@"; } </dev/null
