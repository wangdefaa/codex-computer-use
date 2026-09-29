#!/usr/bin/env python3
"""Fetch the Codex desktop build and extract the Computer Use runtime.

Shared by two entry points, which is why the logic lives here rather than in
either CLI:

    tools/fetch-vendor.py [flags]     maintainer CLI, defaults to <repo>/vendor/macos
    cua.py --fetch-vendor [VERSION]   the shipped artifact, defaults to the
                                      per-user install (~/.codex-computer-use)

Why this exists
---------------
`vendor/macos/` needs three OpenAI components, and the documented way to get
them (README "运行时从哪来") is to copy them out of an already-installed Codex.
That only works on a machine that already has Codex — which is circular if the
whole point is to avoid depending on the desktop app.

This module fetches the same components from OpenAI's own distribution feed, so a
checkout can be provisioned from nothing:

    1. read the Sparkle appcast, pick a build (pinned "verified" or newest)
    2. download the archive and authenticate it with Ed25519 (pinned pubkey)
    3. extract only the three runtime pieces (not the whole ~2 GB app)
    4. codesign-verify every piece and confirm OpenAI's team identifier
    5. install a vendor tree + a provenance record

Feed facts (verified against the live endpoint, see README's test baseline)
-------------------------------------------------------------------------
    feed        https://persistent.oaistatic.com/codex-app-prod/appcast.xml
    archive     .../codex-app-prod/ChatGPT-darwin-<arch>-<version>.zip
    appcast     <title>Codex</title>; each <enclosure> carries
                length + sparkle:edSignature (Ed25519 over the archive bytes)
    app inside  ChatGPT.app, but its CFBundleIdentifier is com.openai.codex
                (the Codex desktop app installs itself under the ChatGPT name)

The feed currently publishes arm64 only; `--arch` exists for other cases but
will report clearly when the feed has nothing to offer.

Trust model
-----------
Two independent checks, both required by default:

  * Ed25519 signature over the archive, verified against the Sparkle public key
    embedded in the Codex app itself. This authenticates *any* version — it does
    not rely on a hash allowlist — so "latest" is as trustworthy as "pinned".
  * `codesign --verify --strict` plus a TeamIdentifier check on every extracted
    component. Even a valid signature is not enough if the artifact is not the
    one this project knows how to talk to.

Verification uses only the standard library: Ed25519 is implemented below in
~40 lines of pure Python (macOS's LibreSSL build has no Ed25519 support, and the
project deliberately has no third-party dependencies).

Examples (identical flags through either entry point)
----------------------------------------------------
    --list                  what the feed publishes
    --dry-run               plan only, download nothing
    (no flag)               the pinned, project-verified build
    --latest                newest published build
    --version 26.924.51851  a specific version
    --zip FILE              an already-downloaded archive
    --from-app [PATH]       extract from an installed bundle (offline)
    --check DIR             re-verify an existing vendor tree

`--from-app` is the offline path: it extracts from an installed bundle and skips
the archive signature, because there is no archive to authenticate.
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

# This module is imported as `lib.vendor_fetch` (by server.py and by the bundled
# single file) but can also be run directly for diagnostics. A relative import
# would fail in the latter case, because the module body runs before
# `if __name__ == "__main__"` can establish a package context.
if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from lib import config
else:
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

# Builds this project has actually been exercised against. `--verified` (the
# default) resolves to the newest entry here. `python3 tests/smoke.py` passing
# against a build is what earns a place in this table.
#
# The baseline is the one recorded in README's "测试基线" section.
VERIFIED_VERSIONS = [
    {
        "version": "26.924.22138",
        "build": "11645",
        "note": "README test baseline (macOS 27.0, arm64)",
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


def sha256_file(path, log):
    digest = hashlib.sha256()
    for chunk in _stream(path, log, "hashing %s for SHA-256"):
        digest.update(chunk)
    return digest.hexdigest()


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
            "  Pass --arch to override, or use --from-app on a machine that "
            "already has Codex installed." % (arch, ", ".join(available)))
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
        "  The feed only keeps recent builds. Re-run with --latest, or pick one\n"
        "  from --list and certify it by running the smoke test."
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
            "  The download looks truncated. Re-run with --resume." % (size, expected_length))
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
    result = subprocess.run(["codesign", "-dv", "--verbose=2", path],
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
    result = subprocess.run(["codesign", "--verify", "--strict", path],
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
    command = ["unzip", "-q", "-o", archive] + wanted + ["-d", workdir]
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode != 0:
        die("unzip failed (%d): %s\n  is %s a Codex app archive?"
            % (result.returncode, _stderr(result), archive))
    app_root = os.path.join(workdir, FEED_APP_NAME)
    if not os.path.isdir(app_root):
        die("archive does not contain %s; unexpected layout" % FEED_APP_NAME)
    return app_root


def locate_installed_app(explicit=None):
    """An installed Codex bundle to extract from, or None."""
    if explicit:
        return explicit if os.path.isdir(explicit) else None
    return config.codex_app()


# --------------------------------------------------------------------------
# install
# --------------------------------------------------------------------------

def install_tree(source_service, source_bin, destination, log):
    """Copy the three components into a vendor tree layout.

    `Codex Computer Use.app` is a sealed bundle, so it is copied with `ditto`
    (never `cp -R`): the seal covers _CodeSignature/CodeResources, and ditto is
    what preserves the bundle structure exactly. The two binaries carry their
    signatures inline and are copied normally. Raises RuntimeError on failure.
    """
    for name in ("node_repl", "node"):
        if not os.path.isfile(os.path.join(source_bin, name)):
            raise RuntimeError("missing %s in the source runtime" % name)
    target_service = os.path.join(destination, SERVICE_NAME)
    os.makedirs(os.path.join(destination, "bin"), exist_ok=True)
    if os.path.exists(target_service):
        shutil.rmtree(target_service)
    result = subprocess.run(["ditto", source_service, target_service],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode != 0:
        raise RuntimeError("ditto failed while copying %s: %s" % (SERVICE_NAME, _stderr(result)))
    log("copied %s" % SERVICE_NAME)
    for name in ("node_repl", "node"):
        target = os.path.join(destination, "bin", name)
        shutil.copy2(os.path.join(source_bin, name), target)
        os.chmod(target, 0o755)
        log("copied bin/%s" % name)
    return destination


def write_provenance(destination, record, log):
    path = os.path.join(destination, "provenance.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(record, handle, indent=2, sort_keys=True)
        handle.write("\n")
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


def cmd_check(tree):
    log("verifying %s" % tree)
    ok, report = verify_tree(tree, log)
    payload = {
        "tree": os.path.abspath(tree),
        "ok": ok,
        "components": report["components"],
        "errors": report["errors"],
        "signed_by": EXPECTED_TEAM_ID,
    }
    provenance = os.path.join(tree, "provenance.json")
    if os.path.isfile(provenance):
        try:
            with open(provenance, "r", encoding="utf-8") as handle:
                payload["provenance"] = json.load(handle)
        except Exception:
            pass
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0 if ok else 1


def cmd_zip(args, arch):
    """Extract from an archive that is already on disk."""
    archive = os.path.abspath(os.path.expanduser(args.zip))
    if not os.path.isfile(archive):
        die("no such archive: %s" % archive)
    release = {"version": "(local archive)", "build": "", "url": None,
               "length": os.path.getsize(archive), "ed_signature": "",
               "date": "", "arch": arch}
    release.update(_feed_entry_for(archive))
    if args.dry_run:
        return print_plan(args, release, archive, None)
    return run_extraction(args, release, archive, from_app=None)


def _feed_entry_for(archive):
    """Best effort: recover a local archive's signature and version from the feed,
    so it can still be authenticated rather than only codesign-checked."""
    name = os.path.basename(archive)
    try:
        releases = parse_appcast(fetch_bytes(FEED_URL))
    except Exception as exc:
        log("could not read the feed (%s); a local archive can only be "
            "checked with codesign" % exc)
        return {}
    for candidate in releases:
        if os.path.basename(candidate["url"]) == name:
            log("matched %s in the feed: version %s, build %s"
                % (name, candidate["version"], candidate["build"] or "?"))
            return candidate
    log("warning: %s is not in the current feed; it can only be "
        "checked with codesign" % name)
    return {}


def cmd_from_app(args):
    """Extract from an installed Codex bundle (offline: no archive to authenticate)."""
    app = locate_installed_app(args.from_app or None)
    if not app:
        die("no installed Codex app found (bundle id %s).\n"
            "  Pass --from-app /path/to/ChatGPT.app, or drop the flag to "
            "download instead." % EXPECTED_BUNDLE_ID)
    log("using installed bundle %s" % app)
    if args.dry_run:
        return print_plan(args, None, None, app)
    return run_extraction(args, None, None, from_app=app)


def cmd_feed(args, arch):
    """List the feed, or pick a build from it, download it and extract it."""
    releases = read_feed()
    if args.list:
        return cmd_list(releases, arch)
    release = choose_release(args, releases, arch)
    archive_dir = args.archive_dir or target_dir_for_archive()
    archive = os.path.join(archive_dir, os.path.basename(release["url"]))
    if args.dry_run:
        return print_plan(args, release, archive, None)
    os.makedirs(archive_dir, exist_ok=True)
    if os.path.isfile(archive) and os.path.getsize(archive) == release["length"]:
        log("reusing %s" % archive)
    else:
        download(release["url"], archive,
                 expected_length=release["length"], resume=args.resume)
    return run_extraction(args, release, archive, from_app=None)


def read_feed():
    log("reading %s" % FEED_URL)
    try:
        releases = parse_appcast(fetch_bytes(FEED_URL))
    except (urllib.error.URLError, ET.ParseError) as exc:
        die("could not read the appcast: %s\n"
            "  Use --zip with a downloaded archive, or --from-app." % exc)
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
        ("--zip", {"metavar": "FILE", "help": "use an already-downloaded archive"}),
        ("--from-app", {"metavar": "PATH", "nargs": "?", "const": "",
                        "help": "extract from an installed Codex bundle instead of "
                                "downloading (default: auto-detect)"}),
        ("--arch", {"metavar": "ARCH", "help": "feed architecture token (default: detected)"}),
    ]),
    ("destination", [
        ("--dest", {"metavar": "DIR", "help": "vendor tree to write (default: %(default)s)"}),
        ("--force", {"action": "store_true", "help": "replace an existing vendor tree"}),
        ("--check", {"metavar": "DIR", "help": "verify an existing tree and exit"}),
        ("--archive-dir", {"metavar": "DIR", "help": "where to keep the downloaded archive"}),
    ]),
    ("behaviour", [
        ("--list", {"action": "store_true", "help": "list published builds and exit"}),
        ("--dry-run", {"action": "store_true",
                       "help": "resolve and print the plan, download nothing"}),
        ("--resume", {"action": "store_true", "help": "resume a partial download"}),
        ("--pubkey", {"metavar": "BASE64", "default": SPARKLE_PUBKEY_B64,
                      "help": "Sparkle Ed25519 public key (default: pinned)"}),
        ("--expect-sha256", {"metavar": "HEX",
                             "help": "also require this SHA-256 for the archive"}),
        ("--skip-signature", {"action": "store_true",
                              "help": "DANGEROUS: skip Ed25519 archive verification"}),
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
    """CLI entry point. `default_dest` lets each caller pick its own default."""
    args = build_parser(default_dest).parse_args(argv)
    if args.check:
        return cmd_check(args.check)
    arch = args.arch or feed_arch()
    if args.zip:
        return cmd_zip(args, arch)
    if args.from_app is not None:
        return cmd_from_app(args)
    return cmd_feed(args, arch)


def target_dir_for_archive():
    if os.environ.get("CUA_FETCH_ARCHIVE_DIR"):
        return os.environ["CUA_FETCH_ARCHIVE_DIR"]
    return os.path.join(tempfile.gettempdir(), "codex-computer-use-archives")


def print_plan(args, release, archive, from_app):
    """Describe what would happen, without downloading or writing anything."""
    release = release or {}
    print(json.dumps({
        "action": "dry-run",
        "source_app": from_app,
        "archive": archive,
        "version": release.get("version"),
        "build": release.get("build"),
        "url": release.get("url"),
        "bytes": release.get("length"),
        "arch": release.get("arch"),
        "dest": os.path.abspath(os.path.expanduser(args.dest)),
        "signature": ("skip (--skip-signature)" if args.skip_signature
                      else "ed25519 (pin %s...)" % args.pubkey[:16]),
        "verified_pin": bool(release.get("verified")),
    }, indent=2, sort_keys=True))
    return 0


# --------------------------------------------------------------------------
# extraction pipeline
# --------------------------------------------------------------------------

def run_extraction(args, release, archive, from_app):
    """Shared tail: authenticate, extract, verify, install, record."""
    destination = os.path.abspath(os.path.expanduser(args.dest))
    release = release or {}
    existing = os.path.join(destination, SERVICE_NAME)
    if os.path.isdir(existing) and not args.force:
        die("%s already exists; pass --force to replace it" % existing)

    signature = authenticate_archive(args, release, archive) if archive else {"checked": False}
    origin, app = stage_and_install(release, archive, from_app, destination)

    log("re-verifying the installed tree")
    ok, report = verify_tree(destination, log)
    if not ok:
        die("the installed tree failed verification:\n  - %s"
            % "\n  - ".join(report["errors"]))
    record = provenance_record(origin, app, release, signature, report)
    print(json.dumps({
        "ok": True,
        "dest": destination,
        "version": app["version"],
        "build": app["build"],
        "bundle_id": app["bundle_id"],
        "signature_verified": signature.get("checked", False),
        "provenance": write_provenance(destination, record, log),
    }, indent=2))
    return 0


def authenticate_archive(args, release, archive):
    """Ed25519 (and optionally SHA-256) checks on the archive; returns the report."""
    if args.skip_signature:
        log("WARNING: skipping Ed25519 verification (--skip-signature)")
        report = {"checked": False, "reason": "skipped by flag"}
    elif release.get("ed_signature"):
        report = _check_ed25519(args.pubkey, release["ed_signature"], archive)
    else:
        log("warning: the release carries no edSignature; skipping")
        report = {"checked": False}
    if args.expect_sha256:
        actual = sha256_file(archive, log)
        if actual.lower() != args.expect_sha256.lower():
            die("SHA-256 mismatch:\n  expected %s\n  actual   %s"
                % (args.expect_sha256, actual))
        log("SHA-256 matches the expected pin")
        report["sha256"] = actual
    return report


def _check_ed25519(pubkey_b64, signature_b64, archive):
    if not ed25519_verify_file(base64.b64decode(pubkey_b64), signature_b64, archive, log):
        die("Ed25519 verification FAILED for %s.\n"
            "  The archive does not match OpenAI's signature. Do not use "
            "it.\n  If OpenAI rotated the Sparkle key, compare\n"
            "    /usr/libexec/PlistBuddy -c 'Print :SUPublicEDKey' "
            "/Applications/ChatGPT.app/Contents/Info.plist\n"
            "  against --pubkey." % os.path.basename(archive))
    log("Ed25519 signature valid")
    return {"checked": True, "ok": True, "pubkey": pubkey_b64, "ed_signature": signature_b64}


def stage_and_install(release, archive, from_app, destination):
    """Unpack the archive (or use the installed bundle), check it, copy it in.

    Returns (origin, app) for the provenance record.
    """
    workdir = tempfile.mkdtemp(prefix="fetch-vendor-")
    try:
        if from_app:
            source_app, origin = from_app, {"kind": "installed-app", "path": from_app}
        else:
            source_app = extract_from_zip(archive, workdir, log)
            origin = {"kind": "archive", "path": archive, "url": release.get("url")}
        app = check_source_app(source_app, release)
        log("verifying code signatures")
        ok, report = verify_tree_from_app(source_app, log)
        if not ok:
            die("code signature verification failed:\n  - %s"
                % "\n  - ".join(report["errors"]))
        try:
            install_tree(os.path.join(source_app, SERVICE_REL),
                         os.path.join(source_app, CUA_REL, "bin"), destination, log)
        except (RuntimeError, OSError) as exc:
            die(str(exc))
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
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
        "tool": "tools/fetch-vendor.py",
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


if __name__ == "__main__":
    sys.exit(main())
