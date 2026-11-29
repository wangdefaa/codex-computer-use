#!/usr/bin/env python3
"""Download the Codex desktop build and take the Computer Use runtime out of it.

Reached through `cua.py --fetch-vendor [VERSION]`, `--install-vendor` and
`--restore-vendor`; the runtime lands in ~/.codex-computer-use/vendor/macos.

    1. read the Sparkle appcast and pick a build (a verified one, or the newest)
    2. download the archive and check its Ed25519 signature (pinned public key)
    3. extract only the three runtime pieces, not the whole app
    4. codesign-verify every piece and confirm OpenAI's team identifier
    5. install the tree, keeping the one it replaces, and write provenance.json

Feed facts
----------
    feed        https://persistent.oaistatic.com/codex-app-prod/appcast.xml
    archive     .../codex-app-prod/ChatGPT-darwin-<arch>-<version>.zip
    appcast     each <enclosure> carries length + sparkle:edSignature
                (Ed25519 over the archive bytes)
    app inside  ChatGPT.app, whose CFBundleIdentifier is com.openai.codex

The feed publishes arm64 only and keeps only recent builds.

Trust
-----
Both checks are required and neither can be switched off:

  * the Ed25519 signature over the archive, against the Sparkle public key the
    Codex app itself embeds. It authenticates any version, so "latest" is as
    trustworthy as a verified one.
  * `codesign --verify --strict` plus a TeamIdentifier check on every extracted
    component.

Ed25519 is implemented below in pure Python: macOS's LibreSSL has none, and the
project has no third-party dependencies.
"""

import argparse
import base64
import email.utils
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

from . import config

VERSION = config.VERSION

# --------------------------------------------------------------------------
# feed / trust constants
# --------------------------------------------------------------------------

FEED_URL = "https://persistent.oaistatic.com/codex-app-prod/appcast.xml"

# Sparkle Ed25519 public key shipped in the Codex app's Info.plist (SUPublicEDKey).
# Read from /Applications/ChatGPT.app on the documented baseline and confirmed by
# verifying a live appcast signature. If OpenAI rotates it, verification fails
# loudly rather than silently accepting an unsigned archive.
SPARKLE_PUBKEY_B64 = "mNfr1v9t63BfgDtlw4C8lRvSY6uMggIXABDOCi3tS6k="

# OpenAI OpCo, LLC. Every component below is signed by this team.
EXPECTED_TEAM_ID = "2DC432GLL2"

# The outer bundle is named ChatGPT.app but is the Codex desktop app.
FEED_APP_NAME = "ChatGPT.app"
# Identifiers and the in-bundle layout come from lib/config.py so the fetch path
# and the runtime-discovery path cannot drift apart.
EXPECTED_BUNDLE_ID = config.CODEX_BUNDLE_ID
SERVICE_IDENTIFIER = config.CUA_BUNDLE_ID
SERVICE_NAME = config.VENDOR_SERVICE_SUBPATH
CUA_REL = config.CUA_NODE_REL
SERVICE_REL = os.path.join(CUA_REL, config.SERVICE_IN_CUA_NODE)

SPARKLE_NS = "http://www.andymatuschak.org/xml-namespaces/sparkle"
SPARKLE = "{%s}" % SPARKLE_NS

USER_AGENT = "codex-computer-use/%s (vendor fetcher)" % VERSION

# System tools called by absolute path so PATH cannot intercept signature checks
# or bundle copying.
CODESIGN = "/usr/bin/codesign"
UNZIP = "/usr/bin/unzip"
DITTO = "/usr/bin/ditto"

# Builds this project has actually been exercised against; `--fetch-vendor` with
# no version takes the newest one still on the feed. `python3 tests/smoke.py`
# passing against a build is what earns a place in this table.
VERIFIED_VERSIONS = [
    {
        "version": "26.1120.50957",
        "build": "30866",
        "note": "macOS 27.2, arm64; service 26.1119.1002056",
    },
    {
        "version": "26.924.22138",
        "build": "11645",
        "note": "earlier baseline (macOS 27.0, arm64); no longer on the feed",
    },
]

CHUNK = 1 << 20  # 1 MiB


# --------------------------------------------------------------------------
# Ed25519 (stdlib only)
#
# macOS ships LibreSSL without Ed25519, and this project takes no third-party
# dependencies, so verification is implemented directly. It is the classic
# reference construction over Curve25519; only `verify` is needed here.
# A single verification of a 653 MB archive costs ~0.15s plus the SHA-512 pass.
# --------------------------------------------------------------------------

_P = 2 ** 255 - 19
_Q = 2 ** 252 + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, _P - 2, _P)) % _P
_I = pow(2, (_P - 1) // 4, _P)


def _xrecover(y):
    xx = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P)
    x = pow(xx, (_P + 3) // 8, _P)
    if (x * x - xx) % _P != 0:
        x = (x * _I) % _P
    if x % 2 != 0:
        x = _P - x
    return x


def _edwards(p1, p2):
    x1, y1 = p1
    x2, y2 = p2
    k = _D * x1 * x2 * y1 * y2
    x3 = (x1 * y2 + x2 * y1) * pow(1 + k, _P - 2, _P)
    y3 = (y1 * y2 + x1 * x2) * pow(1 - k, _P - 2, _P)
    return (x3 % _P, y3 % _P)


def _scalarmult(point, scalar):
    result = (0, 1)
    while scalar > 0:
        if scalar & 1:
            result = _edwards(result, point)
        point = _edwards(point, point)
        scalar >>= 1
    return result


def _isoncurve(point):
    x, y = point
    return (-x * x + y * y - 1 - _D * x * x * y * y) % _P == 0


def _decodepoint(encoded):
    y = int.from_bytes(encoded, "little") & ~(1 << 255)
    x = _xrecover(y)
    if (x & 1) != ((encoded[31] >> 7) & 1):
        x = _P - x
    point = (x, y)
    if not _isoncurve(point):
        raise ValueError("encoded point is not on the curve")
    return point


_BY = (4 * pow(5, _P - 2, _P)) % _P
_B = (_xrecover(_BY) % _P, _BY)


def _ed25519_check(pubkey, signature, digest):
    """Core verification given SHA-512(R || A || M) already computed.

    Ed25519 hashes the message itself, so the caller must supply that digest
    rather than the message's own hash: `sha512(signature[:32] + pubkey + M)`.
    """
    r_point = _decodepoint(signature[:32])
    a_point = _decodepoint(pubkey)
    s = int.from_bytes(signature[32:], "little")
    if s >= _Q:
        return False
    h = int.from_bytes(digest, "little") % _Q
    return _scalarmult(_B, s) == _edwards(r_point, _scalarmult(a_point, h))


def ed25519_verify_file(pubkey, signature_b64, path, log):
    """Verify an archive's Ed25519 signature without loading it into memory.

    The hash is streamed as `SHA-512(R || A || archive)`, so a 650 MB archive
    costs one sequential read and ~O(1) memory. Signatures cover the archive
    bytes exactly as downloaded (confirmed against OpenAI's own appcast).
    """
    signature = base64.b64decode(signature_b64)
    if len(pubkey) != 32 or len(signature) != 64:
        return False
    digest = hashlib.sha512(signature[:32] + pubkey)
    for chunk in _stream(path, log, "hashing %s"):
        digest.update(chunk)
    log("verifying Ed25519 signature")
    try:
        return _ed25519_check(pubkey, signature, digest.digest())
    except ValueError:
        return False


def _stream(path, log, label):
    """Yield a file's chunks, with a progress line every few seconds."""
    size = os.path.getsize(path)
    log("%s (%.0f MB)" % (label % os.path.basename(path), size / 1048576.0))
    read, started = 0, time.time()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(CHUNK), b""):
            read += len(chunk)
            if time.time() - started > 5:
                log("  ... %.0f%%" % (100.0 * read / max(size, 1)))
                started = time.time()
            yield chunk


# --------------------------------------------------------------------------
# logging helpers
# --------------------------------------------------------------------------

def log(*parts):
    print("[fetch-vendor]", *parts, file=sys.stderr, flush=True)


def die(message, code=1):
    print("fetch-vendor: %s" % message, file=sys.stderr, flush=True)
    raise SystemExit(code)


def _stderr(result):
    return (result.stderr or b"").decode("utf-8", "replace").strip()


# --------------------------------------------------------------------------
# appcast
# --------------------------------------------------------------------------

def fetch_bytes(url, timeout=60):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def parse_appcast(payload):
    """Turn the Sparkle feed into a list of release dicts, newest first."""
    root = ET.fromstring(payload)
    releases = [r for r in map(_release, root.findall(".//item")) if r]
    releases.sort(key=_release_date_key, reverse=True)
    return releases


def _release(item):
    enclosure = item.find("enclosure")
    if enclosure is None or not enclosure.get("url"):
        return None

    def text(tag):
        return (item.findtext(tag) or "").strip()

    try:
        length = int(enclosure.get("length") or 0)
    except ValueError:
        length = 0
    return {
        "version": text("title"),
        "build": text(SPARKLE + "version"),
        "date": text("pubDate"),
        "min_os": text(SPARKLE + "minimumSystemVersion"),
        "arch": text(SPARKLE + "hardwareRequirements"),
        "url": enclosure.get("url"),
        "length": length,
        "ed_signature": enclosure.get(SPARKLE + "edSignature") or "",
    }


def _release_date_key(release):
    """Sort key: dated releases by date, undated ones last."""
    try:
        return (True, email.utils.parsedate_to_datetime(release["date"]))
    except (TypeError, ValueError):
        return (False, None)


def feed_arch():
    """Architecture token used in feed URL names."""
    machine = platform.machine()
    return {"arm64": "arm64", "aarch64": "arm64",
            "x86_64": "x64", "amd64": "x64"}.get(machine, machine)


def arch_matches(release, arch):
    declared = (release.get("arch") or "").strip()
    if declared:
        return declared.lower() == arch.lower()
    # No hardwareRequirements: fall back to the URL name.
    return "-%s-" % arch in release["url"]


def select_release(releases, arch, want_version=None, want_latest=False):
    """Pick one release, or explain why none matched."""
    pool = [r for r in releases if arch_matches(r, arch)]
    if not pool:
        available = sorted({(r.get("arch") or "?") for r in releases})
        die("the feed publishes no %s build (feed architectures: %s).\n"
            "  On a machine that already has Codex installed, copy its runtime "
            "with --install-vendor." % (arch, ", ".join(available)))
    if want_version:
        return _pick_version(pool, want_version, arch)
    if want_latest:
        return pool[0]
    return _pick_verified(pool)


def _pick_version(pool, want_version, arch):
    for release in pool:
        if want_version in (release["version"], release["build"]):
            return release
    die("version %r is not in the feed. Newest %d published for %s:\n%s"
        % (want_version, min(len(pool), 10), arch,
           "\n".join("    %s  %s  build %s"
                     % (r["version"], r["date"][:16], r["build"])
                     for r in pool[:10])))


def _pick_verified(pool):
    """The default: the newest build this project has been tested against."""
    verified = sorted((v["version"] for v in VERIFIED_VERSIONS),
                      key=lambda v: [int(p) for p in v.split(".") if p.isdigit()],
                      reverse=True)
    for version in verified:
        for release in pool:
            if release["version"] == version:
                return dict(release, verified=True)
    die("none of the verified versions (%s) are still published.\n"
        "  The feed only keeps recent builds. Re-run with --fetch-vendor latest, or pick one\n"
        "  from --vendor-list and certify it by running the smoke test."
        % ", ".join(verified))


# --------------------------------------------------------------------------
# download
# --------------------------------------------------------------------------

def download(url, destination, expected_length=0, resume=False):
    """Stream a URL to disk with a progress line and optional resume."""
    part = destination + ".part"
    have = os.path.getsize(part) if resume and os.path.isfile(part) else 0
    with _open_download(url, have) as response:
        if have and response.status != 206:
            log("server ignored the range request; restarting the download")
            have = 0
        declared = int(response.headers.get("Content-Length") or 0)
        total = (have + declared) if declared else (expected_length or 0)
        log("downloading %s (%.0f MB)" % (os.path.basename(destination), total / 1048576.0))
        with open(part, "ab" if have else "wb") as handle:
            _copy_with_progress(response, handle, have, total)

    size = os.path.getsize(part)
    if expected_length and size != expected_length:
        die("size mismatch: got %d bytes, the feed declared %d.\n"
            "  The download looks truncated; try again." % (size, expected_length))
    os.replace(part, destination)
    log("downloaded %.0f MB to %s" % (size / 1048576.0, destination))
    return size


def _open_download(url, have):
    headers = {"User-Agent": USER_AGENT}
    if have:
        headers["Range"] = "bytes=%d-" % have
        log("resuming at %.0f MB" % (have / 1048576.0))
    try:
        return urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60)
    except urllib.error.HTTPError as exc:
        die("download failed: HTTP %s for %s" % (exc.code, url))
    except urllib.error.URLError as exc:
        die("download failed: %s\n  url: %s" % (exc.reason, url))


def _copy_with_progress(response, handle, have, total):
    read = have
    started = last = time.time()
    for chunk in iter(lambda: response.read(CHUNK), b""):
        handle.write(chunk)
        read += len(chunk)
        now = time.time()
        if now - last < 1.0:
            continue
        last = now
        speed = (read - have) / max(now - started, 0.001) / 1048576.0
        if total:
            log("  %5.1f%%  %6.0f MB  %5.1f MB/s"
                % (100.0 * read / total, read / 1048576.0, speed))
        else:
            log("  %6.0f MB  %5.1f MB/s" % (read / 1048576.0, speed))


# --------------------------------------------------------------------------
# codesign
# --------------------------------------------------------------------------

def codesign_details(path):
    """(identifier, team_identifier) from `codesign -dv` (reported on stderr)."""
    result = subprocess.run([CODESIGN, "-dv", "--verbose=2", path],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    identifier = team = None
    for line in _stderr(result).splitlines():
        if line.startswith("Identifier="):
            identifier = line.split("=", 1)[1].strip()
        elif line.startswith("TeamIdentifier="):
            team = line.split("=", 1)[1].strip()
    return identifier, team


def verify_component(path, label, errors, log):
    """codesign-verify one component and check OpenAI's team identifier."""
    if not os.path.exists(path):
        errors.append("%s: missing at %s" % (label, path))
        return None
    result = subprocess.run([CODESIGN, "--verify", "--strict", path],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode != 0:
        errors.append("%s: signature check failed: %s" % (label, _stderr(result) or "unknown"))
        return None
    identifier, team = codesign_details(path)
    if team != EXPECTED_TEAM_ID:
        errors.append("%s: TeamIdentifier is %r, expected %r"
                      % (label, team, EXPECTED_TEAM_ID))
        return None
    log("  ok  %-26s id=%s team=%s" % (label, identifier, team))
    return {"identifier": identifier, "team": team}


def verify_components(service, bin_dir, log):
    """Verify the service bundle, its executable and both binaries. Returns (ok, report)."""
    errors, components = [], {}
    for label, path, expected_id in (
            (SERVICE_NAME, service, SERVICE_IDENTIFIER),
            ("SkyComputerUseService",
             os.path.join(service, "Contents", "MacOS", "SkyComputerUseService"),
             SERVICE_IDENTIFIER),
            ("bin/node_repl", os.path.join(bin_dir, "node_repl"), "node_repl"),
            ("bin/node", os.path.join(bin_dir, "node"), "node")):
        info = verify_component(path, label, errors, log)
        if not info:
            continue
        if info["identifier"] != expected_id:
            errors.append("%s: Identifier is %r, expected %r"
                          % (label, info["identifier"], expected_id))
        components[label] = info
    return (not errors), {"components": components, "errors": errors}


def verify_tree(tree, log):
    """Full verification of a vendor tree. Returns (ok, report)."""
    ok, report = verify_components(os.path.join(tree, SERVICE_NAME),
                                   os.path.join(tree, "bin"), log)
    node_repl = os.path.join(tree, "bin", "node_repl")
    if os.path.isfile(node_repl) and not os.access(node_repl, os.X_OK):
        report["errors"].append("bin/node_repl is not executable")
        ok = False
    return ok, report


def verify_tree_from_app(app_path, log):
    """Verify the components inside a source app bundle before copying."""
    return verify_components(os.path.join(app_path, SERVICE_REL),
                             os.path.join(app_path, CUA_REL, "bin"), log)


# --------------------------------------------------------------------------
# extraction
# --------------------------------------------------------------------------

def extract_from_zip(archive, workdir, log):
    """Pull only the runtime pieces out of the app archive."""
    # Only these four paths are needed: the outer Info.plist (to confirm the
    # build), the two binaries, and every file of the sealed service bundle.
    # Extracting the whole ~2 GB app would be wasteful.
    wanted = [
        "%s/Contents/Info.plist" % FEED_APP_NAME,
        "%s/%s/bin/node" % (FEED_APP_NAME, CUA_REL),
        "%s/%s/bin/node_repl" % (FEED_APP_NAME, CUA_REL),
        "%s/%s/*" % (FEED_APP_NAME, SERVICE_REL),
    ]
    log("extracting the runtime from %s" % os.path.basename(archive))
    command = [UNZIP, "-q", "-o", archive] + wanted + ["-d", workdir]
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode != 0:
        die("unzip failed (%d): %s\n  is %s a Codex app archive?"
            % (result.returncode, _stderr(result), archive))
    app_root = os.path.join(workdir, FEED_APP_NAME)
    if not os.path.isdir(app_root):
        die("archive does not contain %s; unexpected layout" % FEED_APP_NAME)
    return app_root


# --------------------------------------------------------------------------
# install
# --------------------------------------------------------------------------

# The runtime a replacement pushed out is kept next to the new one, one generation
# deep: a build that turns out not to work with this project can be undone.
PREVIOUS_SUFFIX = ".previous"
STAGING_SUFFIX = ".staging"


def previous_tree(destination):
    return os.path.abspath(os.path.expanduser(destination)).rstrip(os.sep) + PREVIOUS_SUFFIX


def staging_tree(destination):
    return os.path.abspath(os.path.expanduser(destination)).rstrip(os.sep) + STAGING_SUFFIX


def tree_complete(tree):
    """True when `tree` holds every piece of a runtime: service bundle, its binary,
    node_repl and node."""
    return config.tree_complete(tree)


def _remove_tree(path):
    """Remove a directory, file or symlink if present."""
    if not os.path.lexists(path):
        return
    if os.path.islink(path) or not os.path.isdir(path):
        try:
            os.unlink(path)
        except OSError:
            pass
    else:
        shutil.rmtree(path, ignore_errors=True)


def recover_interrupted(destination, log):
    """Put back a complete runtime left in `.swap` or `.previous.old` by an interrupted
    swap when its original place is empty; remove any other leftover."""
    destination = os.path.abspath(os.path.expanduser(destination)).rstrip(os.sep)
    previous = previous_tree(destination)
    for leftover, home in ((destination + ".swap", destination),
                           (destination + ".previous.old", previous)):
        if not os.path.lexists(leftover):
            continue
        if not os.path.lexists(home) and tree_complete(leftover):
            os.rename(leftover, home)
            log("recovered interrupted runtime to %s" % home)
        else:
            _remove_tree(leftover)


def set_aside(destination, log):
    """Move a complete runtime that is about to be replaced to `<destination>.previous`.

    Returns that path, or None when `destination` does not hold a complete runtime.
    Processes started from the old tree keep running from it until they exit.
    """
    destination = os.path.abspath(os.path.expanduser(destination)).rstrip(os.sep)
    recover_interrupted(destination, log)
    if not tree_complete(destination):
        return None
    previous = previous_tree(destination)
    _remove_tree(previous)
    os.rename(destination, previous)
    log("kept the replaced runtime as %s" % previous)
    return previous


def restore_previous(destination, log):
    """Swap `destination` with the complete runtime set aside by the last replacement.

    When `destination` itself holds a complete runtime it becomes the kept one, so
    restoring twice is a round trip; an incomplete directory at `destination` is
    removed instead of landing in `<destination>.previous`. Returns False when no
    complete runtime is kept.
    """
    destination = os.path.abspath(os.path.expanduser(destination)).rstrip(os.sep)
    recover_interrupted(destination, log)
    previous = previous_tree(destination)
    if not tree_complete(previous):
        return False
    parked = destination + ".swap"
    _remove_tree(parked)
    had_dest = os.path.lexists(destination)
    keep_current = tree_complete(destination)
    if had_dest:
        os.rename(destination, parked)
    try:
        os.rename(previous, destination)
    except Exception:
        if had_dest and os.path.lexists(parked) and not os.path.lexists(destination):
            os.rename(parked, destination)
        raise
    if keep_current:
        os.rename(parked, previous)
    elif had_dest:
        _remove_tree(parked)
    log("restored %s" % destination)
    return True


def stage_tree(source_service, source_bin, destination, log):
    """Copy the three components into `<destination>.staging` beside `destination`.

    Nothing at `destination` or `<destination>.previous` is touched, so a failure at
    any step leaves the runtime in use alone and cleans up the partial staging folder.
    Raises RuntimeError or OSError on failure.
    """
    for name in ("node_repl", "node"):
        if not os.path.isfile(os.path.join(source_bin, name)):
            raise RuntimeError("missing %s in the source runtime" % name)
    destination = os.path.abspath(os.path.expanduser(destination)).rstrip(os.sep)
    staging = staging_tree(destination)
    parent = os.path.dirname(destination)
    if parent:
        os.makedirs(parent, exist_ok=True)
    _remove_tree(staging)
    try:
        _copy_components(source_service, source_bin, staging, log)
    except Exception:
        _remove_tree(staging)
        raise
    return staging


def commit_tree(staging, destination, log):
    """Put a complete staged tree into `destination`, keeping a complete replaced
    runtime as `<destination>.previous`.

    An existing `<destination>.previous` is replaced only once `staging` is safely in
    `destination`; an incomplete directory at `destination` is removed instead of
    moving into `<destination>.previous`.
    """
    destination = os.path.abspath(os.path.expanduser(destination)).rstrip(os.sep)
    recover_interrupted(destination, log)
    previous = previous_tree(destination)
    parked = destination + ".swap"
    _remove_tree(parked)
    had_dest = os.path.lexists(destination)
    keep_old = tree_complete(destination)
    if had_dest:
        os.rename(destination, parked)
    try:
        os.rename(staging, destination)
    except Exception:
        if had_dest and os.path.lexists(parked) and not os.path.lexists(destination):
            os.rename(parked, destination)
        raise
    if keep_old:
        old_previous = destination + ".previous.old"
        _remove_tree(old_previous)
        had_prev = os.path.lexists(previous)
        if had_prev:
            os.rename(previous, old_previous)
        try:
            os.rename(parked, previous)
        except Exception:
            if had_prev and os.path.lexists(old_previous) and not os.path.lexists(previous):
                os.rename(old_previous, previous)
            _remove_tree(parked)
            raise
        if had_prev:
            _remove_tree(old_previous)
        log("kept the replaced runtime as %s" % previous)
    elif had_dest:
        _remove_tree(parked)
    return destination


def install_tree(source_service, source_bin, destination, log):
    """Copy the three components into a vendor tree layout via a staging folder.

    `Codex Computer Use.app` is a sealed bundle, so it is copied with `/usr/bin/ditto`
    (never `cp -R`): the seal covers _CodeSignature/CodeResources, and ditto is
    what preserves the bundle structure exactly. The two binaries carry their
    signatures inline and are copied normally. The copy is staged beside
    `destination` and swapped in only once complete, so a failure leaves any
    existing runtime and `<destination>.previous` untouched and leaves no half tree
    behind. Raises RuntimeError or OSError on failure.
    """
    destination = os.path.abspath(os.path.expanduser(destination)).rstrip(os.sep)
    recover_interrupted(destination, log)
    staging = stage_tree(source_service, source_bin, destination, log)
    try:
        return commit_tree(staging, destination, log)
    finally:
        _remove_tree(staging)


def _copy_components(source_service, source_bin, destination, log):
    target_service = os.path.join(destination, SERVICE_NAME)
    os.makedirs(os.path.join(destination, "bin"), exist_ok=True)
    if os.path.exists(target_service):
        shutil.rmtree(target_service)
    result = subprocess.run([DITTO, source_service, target_service],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode != 0:
        raise RuntimeError("ditto failed while copying %s: %s" % (SERVICE_NAME, _stderr(result)))
    log("copied %s" % SERVICE_NAME)
    for name in ("node_repl", "node"):
        target = os.path.join(destination, "bin", name)
        shutil.copy2(os.path.join(source_bin, name), target)
        os.chmod(target, 0o755)
        log("copied bin/%s" % name)


def _write_provenance_file(path, record):
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(record, handle, indent=2, sort_keys=True)
        handle.write("\n")


def write_provenance(destination, record, log):
    path = os.path.join(destination, "provenance.json")
    _write_provenance_file(path, record)
    log("wrote %s" % path)
    return path


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------

def cmd_list(releases, arch):
    print("feed: %s" % FEED_URL)
    print("host architecture: %s (feed token: %s)" % (platform.machine(), arch))
    print("")
    print("%-3s %-18s %-8s %-18s %10s  %s"
          % ("", "version", "build", "published", "size", "arch"))
    verified = {v["version"] for v in VERIFIED_VERSIONS}
    for release in releases:
        marks = []
        if release["version"] in verified:
            marks.append("verified")
        if not arch_matches(release, arch):
            marks.append("other-arch")
        print("%-3s %-18s %-8s %-18s %9.0fM  %s%s"
              % ("<-" if arch_matches(release, arch) else "",
                 release["version"], release["build"], release["date"][:16],
                 release["length"] / 1048576.0, release["arch"] or "?",
                 ("  [" + ", ".join(marks) + "]") if marks else ""))
    return 0


def cmd_feed(args, arch):
    """List the feed, or pick a build from it, download it and extract it."""
    releases = read_feed()
    if args.list:
        return cmd_list(releases, arch)
    release = choose_release(args, releases, arch)
    archive_dir = args.archive_dir or target_dir_for_archive()
    archive = os.path.join(archive_dir, os.path.basename(release["url"]))
    if args.dry_run:
        return print_plan(args, release, archive)
    os.makedirs(archive_dir, exist_ok=True)
    if os.path.isfile(archive) and os.path.getsize(archive) == release["length"]:
        log("reusing %s" % archive)
    else:
        download(release["url"], archive,
                 expected_length=release["length"], resume=args.resume)
    return run_extraction(args, release, archive)


def read_feed():
    log("reading %s" % FEED_URL)
    try:
        releases = parse_appcast(fetch_bytes(FEED_URL))
    except (urllib.error.URLError, ET.ParseError) as exc:
        die("could not read the appcast: %s\n"
            "  If the Codex desktop app is already installed, copy its runtime "
            "with --install-vendor." % exc)
    if not releases:
        die("the appcast contained no releases")
    return releases


def choose_release(args, releases, arch):
    chosen = [name for name, value in (("--latest", args.latest),
                                       ("--verified", args.verified),
                                       ("--version", args.version)) if value]
    if len(chosen) > 1:
        die("%s cannot be combined; pick one source" % " and ".join(chosen))
    release = select_release(releases, arch, want_version=args.version,
                             want_latest=args.latest)
    log("build %s (%s), published %s, %.0f MB"
        % (release["version"], release["build"] or "?",
           release["date"][:16], release["length"] / 1048576.0))
    if release.get("verified"):
        log("this build is in the project's verified list")
    return release


# (flag, argparse options) per group, in --help order. `--dest` gets its default
# from the caller, so each entry point can pick its own.
_ARGUMENT_GROUPS = [
    ("source", [
        ("--verified", {"action": "store_true",
                        "help": "use the pinned, tested build (default)"}),
        ("--latest", {"action": "store_true",
                      "help": "use the newest build the feed publishes"}),
        ("--version", {"metavar": "VERSION",
                       "help": "use a specific published version (or build number)"}),
        ("--arch", {"metavar": "ARCH", "help": "feed architecture token (default: detected)"}),
    ]),
    ("destination", [
        ("--dest", {"metavar": "DIR", "help": "vendor tree to write (default: %(default)s)"}),
        ("--force", {"action": "store_true", "help": "replace an existing vendor tree"}),
        ("--archive-dir", {"metavar": "DIR", "help": "where to keep the downloaded archive"}),
    ]),
    ("behaviour", [
        ("--list", {"action": "store_true", "help": "list published builds and exit"}),
        ("--dry-run", {"action": "store_true",
                       "help": "resolve and print the plan, download nothing"}),
        ("--resume", {"action": "store_true", "help": "resume a partial download"}),
    ]),
]


def build_parser(default_dest=None):
    parser = argparse.ArgumentParser(
        prog="fetch-vendor",
        description="Download a Codex build and extract the Computer Use runtime "
                    "into a vendor tree.")
    for title, arguments in _ARGUMENT_GROUPS:
        group = parser.add_argument_group(title)
        for flag, options in arguments:
            group.add_argument(flag, **options)
    parser.set_defaults(dest=default_dest or config.VENDOR_HOME_TREE)
    return parser


def main(argv=None, default_dest=None):
    """What `--fetch-vendor` and `--vendor-list` run. `default_dest` is where to install."""
    args = build_parser(default_dest).parse_args(argv)
    return cmd_feed(args, args.arch or feed_arch())


def target_dir_for_archive():
    if os.environ.get("CUA_FETCH_ARCHIVE_DIR"):
        return os.environ["CUA_FETCH_ARCHIVE_DIR"]
    return os.path.join(tempfile.gettempdir(), "codex-computer-use-archives")


def print_plan(args, release, archive):
    """Describe what would happen, without downloading or writing anything."""
    print(json.dumps({
        "action": "dry-run",
        "archive": archive,
        "version": release.get("version"),
        "build": release.get("build"),
        "url": release.get("url"),
        "bytes": release.get("length"),
        "arch": release.get("arch"),
        "dest": os.path.abspath(os.path.expanduser(args.dest)),
        "signature": "ed25519 (pin %s...)" % SPARKLE_PUBKEY_B64[:16],
        "verified_pin": bool(release.get("verified")),
    }, indent=2, sort_keys=True))
    return 0


# --------------------------------------------------------------------------
# extraction pipeline
# --------------------------------------------------------------------------

def run_extraction(args, release, archive):
    """After the download: authenticate, extract, stage, verify, commit, record."""
    destination = os.path.abspath(os.path.expanduser(args.dest)).rstrip(os.sep)
    try:
        recover_interrupted(destination, log)
    except OSError as exc:
        die(str(exc))
    existing = os.path.join(destination, SERVICE_NAME)
    if os.path.isdir(existing) and not args.force:
        die("%s already exists; pass --force to replace it" % existing)

    signature = authenticate_archive(release, archive)
    staging, origin, app = stage_from_archive(release, archive, destination)
    try:
        log("re-verifying the staged tree")
        ok, report = verify_tree(staging, log)
        if not ok:
            die("the staged tree failed verification:\n  - %s"
                % "\n  - ".join(report["errors"]))
        record = provenance_record(origin, app, release, signature, report)
        try:
            _write_provenance_file(os.path.join(staging, "provenance.json"), record)
            commit_tree(staging, destination, log)
        except (RuntimeError, OSError) as exc:
            die(str(exc))
        provenance = os.path.join(destination, "provenance.json")
        log("wrote %s" % provenance)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    print(json.dumps({
        "ok": True,
        "dest": destination,
        "version": app["version"],
        "build": app["build"],
        "bundle_id": app["bundle_id"],
        "signature_verified": signature.get("checked", False),
        "provenance": provenance,
    }, indent=2))
    return 0


def authenticate_archive(release, archive):
    """Check the archive against OpenAI's Ed25519 signature; returns the report.

    There is no way to skip this: a feed entry without a signature is refused.
    """
    if not release.get("ed_signature"):
        die("the feed entry for %s carries no edSignature; refusing to use it"
            % os.path.basename(archive))
    return _check_ed25519(SPARKLE_PUBKEY_B64, release["ed_signature"], archive)


def _check_ed25519(pubkey_b64, signature_b64, archive):
    if not ed25519_verify_file(base64.b64decode(pubkey_b64), signature_b64, archive, log):
        die("Ed25519 verification FAILED for %s.\n"
            "  The archive does not match OpenAI's signature. Do not use "
            "it.\n  If OpenAI rotated the Sparkle key, compare\n"
            "    /usr/libexec/PlistBuddy -c 'Print :SUPublicEDKey' "
            "/Applications/ChatGPT.app/Contents/Info.plist\n"
            "  against SPARKLE_PUBKEY_B64 in lib/vendor_fetch.py." % os.path.basename(archive))
    log("Ed25519 signature valid")
    return {"checked": True, "ok": True, "pubkey": pubkey_b64, "ed_signature": signature_b64}


def stage_from_archive(release, archive, destination):
    """Unpack the archive, check what is in it, and stage it beside `destination`.

    Returns (staging, origin, app). Nothing at `destination` or `<destination>.previous`
    is touched.
    """
    workdir = tempfile.mkdtemp(prefix="fetch-vendor-")
    try:
        source_app = extract_from_zip(archive, workdir, log)
        origin = {"kind": "archive", "path": archive, "url": release.get("url")}
        app = check_source_app(source_app, release)
        log("verifying code signatures")
        ok, report = verify_tree_from_app(source_app, log)
        if not ok:
            die("code signature verification failed:\n  - %s"
                % "\n  - ".join(report["errors"]))
        try:
            staging = stage_tree(os.path.join(source_app, SERVICE_REL),
                                 os.path.join(source_app, CUA_REL, "bin"),
                                 destination, log)
        except (RuntimeError, OSError) as exc:
            die(str(exc))
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    return staging, origin, app


def stage_and_install(release, archive, destination):
    """Unpack the archive, check what is in it, copy it in.

    Returns (origin, app) for the provenance record.
    """
    staging, origin, app = stage_from_archive(release, archive, destination)
    try:
        commit_tree(staging, destination, log)
    except (RuntimeError, OSError) as exc:
        die(str(exc))
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return origin, app


def check_source_app(source_app, release):
    """Confirm the bundle is a Codex build, and the one the feed promised."""
    info = config.bundle_info(source_app)
    app = {"bundle_id": info.get("CFBundleIdentifier"),
           "version": info.get("CFBundleShortVersionString"),
           "build": info.get("CFBundleVersion")}
    log("source app: %s version %s (build %s)"
        % (app["bundle_id"] or "?", app["version"] or "?", app["build"] or "?"))
    if app["bundle_id"] != EXPECTED_BUNDLE_ID:
        die("unexpected bundle identifier %r; expected %r.\n"
            "  This does not look like a Codex build."
            % (app["bundle_id"], EXPECTED_BUNDLE_ID))
    expected = release.get("version")
    if expected not in ("(local archive)", None) and app["version"] not in (None, "", expected):
        die("version mismatch: archive contains %s, the feed said %s"
            % (app["version"], expected))
    return app


def provenance_record(origin, app, release, signature, report):
    return {
        "tool": "codex-computer-use",
        "tool_version": VERSION,
        "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "origin": origin,
        "app": app,
        "feed": {"url": FEED_URL, "version": release.get("version"),
                 "release_date": release.get("date"),
                 "verified_pin": bool(release.get("verified"))},
        "signature": signature,
        "components": report["components"],
        "expected_team_id": EXPECTED_TEAM_ID,
    }

