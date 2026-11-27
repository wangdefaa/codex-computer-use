#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""codex-computer-use — single-file build.

GENERATED FILE. Do not edit; edit the sources under lib/ and server.py, then run
`python3 tools/build-single-file.py`.

Exposes OpenAI's Computer Use service to any MCP host (or plain shell), without
the Codex desktop app running and without the 314 MB `codex` CLI:

    MCP host --stdio--> this file --js eval--> node_repl --unix socket--> service

Two entry points share this one file, selected by argv[1]:

    <this file> ...                MCP server on stdio (also --preflight, --status,
                                   --call, --list-tools, --install-agent, --daemon, ...)
    <this file> app-server ...     stand-in for `codex app-server`, which the
                                   Computer Use service spawns.

Reviewing it: every embedded source is a readable raw string literal below, and
`<this file> --unpack DIR` writes them all back out as separate files.

Credentials: the embedded app-server shim answers authentication queries with
empty values by default and never reads ~/.codex/auth.json. See CUA_SHIM_AUTH.
"""

import os
import sys
import types

BUILD_ID = "2026-11-27T04:08:22Z"
VERSION = "1.0.0"

_SOURCES = {}

_SOURCES['lib/config.py'] = r'''"""Path and configuration discovery for the Codex Computer Use bridge.

Everything here is intentionally dependency-free (stdlib only, Python 3.9+),
because the server is launched directly by arbitrary MCP clients.
"""

import copy
import glob
import json
import os
import plistlib
import shutil
import tempfile
import time
import urllib.parse

# Version of this project; every module and the bundler read it from here.
VERSION = "1.0.0"

CODEX_APP_CANDIDATES = [
    "/Applications/ChatGPT.app",
    "/Applications/Codex.app",
    os.path.expanduser("~/Applications/ChatGPT.app"),
]

CUA_GROUP = "2DC432GLL2.com.openai.sky.CUAService"
CUA_BUNDLE_ID = "com.openai.sky.CUAService"
CODEX_BUNDLE_ID = "com.openai.codex"
API_VERSION = "CodexComputerUseIPC-5"

# Absolute path of the running entry point, set by the single-file bootstrap.
# `guard.shim_entry()` uses it to generate the `codex` wrapper that points the
# service back at this same file; stays None in a source checkout, where the
# shim module is invoked directly instead.
SELF_PATH = None

# /Applications/ChatGPT.app is what the Codex desktop app installs itself as on
# this host (its CFBundleIdentifier is com.openai.codex, not com.openai.chat).


def codex_home():
    return os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")


# --------------------------------------------------------------------------
# vendored runtime
#
# The project can carry its own copies of the two OpenAI binaries it needs:
#
#     vendor/macos/Codex Computer Use.app   (SkyComputerUseService)
#     vendor/macos/bin/node_repl            (the signed peer the socket accepts)
#     vendor/macos/bin/node                 (the JS runtime node_repl spawns)
#
# Copying preserves the code signature, the application-group entitlement and the
# Designated Requirement, so the copies are interchangeable with the originals.
# --------------------------------------------------------------------------

VENDOR_ENV = "CUA_VENDOR_DIR"
VENDOR_ENVS = "CUA_VENDOR_DIRS"
VENDOR_SERVICE_SUBPATH = "Codex Computer Use.app"

# Where the runtime lives inside the Codex app bundle. vendor_fetch reads the
# same layout out of a downloaded archive.
CUA_NODE_REL = os.path.join("Contents", "Resources", "cua_node")
SERVICE_IN_CUA_NODE = os.path.join("lib", "node_modules", "@oai", "sky",
                                   VENDOR_SERVICE_SUBPATH)

# Stable per-user home for the extracted runtime. Installing here is what lets an
# installed skill (whose own directory may be a symlink into ~/.claude/skills)
# find a runtime without a project checkout being present.
VENDOR_HOME = os.path.join(os.path.expanduser("~"), ".codex-computer-use")
# Where `--install-vendor` writes by default; also one of the search paths.
VENDOR_HOME_TREE = os.path.join(VENDOR_HOME, "vendor", "macos")


def _script_anchor():
    """Directory of the running entry point (bundle) or of the package root."""
    if SELF_PATH:
        return os.path.dirname(SELF_PATH)
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def vendor_search_paths():
    """Every location probed for a vendored runtime, in priority order.

    1. `CUA_VENDOR_DIRS` / `CUA_VENDOR_DIR` — explicit, wins outright
    2. `~/.codex-computer-use` — the per-user install (`--install-vendor`); an
       explicit act by the user, so it outranks a checkout
    3. `<ancestor>/vendor/macos` — the checkout, walking up from the entry point
    4. installed Codex components — the hard fallback, handled by the callers

    `vendor_report()` shows every candidate and why one did or did not win; more
    than one usable tree is reported so the choice is never silent.
    """
    paths = []
    for candidate in (_env_vendor_paths() + [VENDOR_HOME_TREE, VENDOR_HOME]
                      + _checkout_vendor_paths()):
        candidate = os.path.abspath(os.path.expanduser(candidate))
        if candidate not in paths:
            paths.append(candidate)
    return paths


def _env_vendor_paths():
    out = []
    for name in (VENDOR_ENVS, VENDOR_ENV):
        for part in (os.environ.get(name) or "").split(os.pathsep):
            part = part.strip()
            if part:
                out += [part, os.path.join(part, "vendor", "macos")]
    return out


def _checkout_vendor_paths():
    out, node = [], _script_anchor()
    for _ in range(6):
        out.append(os.path.join(node, "vendor", "macos"))
        parent = os.path.dirname(node)
        if parent == node:
            break
        node = parent
    return out


def vendor_dir(exclude=None):
    """Locate a vendored runtime tree, or None. `exclude` skips one tree."""
    skip = os.path.abspath(os.path.expanduser(exclude)) if exclude else None
    for path in vendor_search_paths():
        if path != skip and os.path.isdir(os.path.join(path, VENDOR_SERVICE_SUBPATH)):
            return path
    return None


def vendor_report():
    """Per-candidate diagnostics: what exists and what is missing where."""
    report = []
    for path in vendor_search_paths():
        has_service = os.path.isdir(os.path.join(path, VENDOR_SERVICE_SUBPATH))
        has_repl = os.path.isfile(os.path.join(path, "bin", "node_repl"))
        has_node = os.path.isfile(os.path.join(path, "bin", "node"))
        report.append({
            "path": path,
            "service": has_service,
            "node_repl": has_repl,
            "node": has_node,
            "usable": has_service and has_repl and has_node,
        })
    return report


def vendored_service_app():
    root = vendor_dir()
    if not root:
        return None
    path = os.path.join(root, VENDOR_SERVICE_SUBPATH)
    return path if os.path.isdir(path) else None


def vendored_bin(name):
    root = vendor_dir()
    if not root:
        return None
    path = os.path.join(root, "bin", name)
    return path if os.path.isfile(path) else None


def socket_path():
    override = os.environ.get("SKY_CUA_SERVICE_NATIVE_PIPE_PATH")
    if override and override.strip():
        return override.strip()
    return os.path.join(
        os.path.expanduser("~"),
        "Library", "Group Containers", CUA_GROUP, "IPC", "computeruse.sock",
    )


# --------------------------------------------------------------------------
# components installed by Codex
# --------------------------------------------------------------------------

def cua_service_app():
    """Locate `Codex Computer Use.app` (SkyComputerUseService).

    Prefers the vendored copy, then an explicit override, then the locations the
    Codex installer uses. Falls back to the canonical path, for error messages.
    """
    override = (os.environ.get("SKY_CUA_SERVICE_PATH") or "").strip()
    return (vendored_service_app() or override or installed_service_app()
            or os.path.join(codex_home(), "computer-use", VENDOR_SERVICE_SUBPATH))


def installed_service_app():
    """The service bundle as shipped by Codex, or None."""
    for path in (os.path.join(codex_home(), "computer-use", VENDOR_SERVICE_SUBPATH),
                 os.path.join(os.path.expanduser("~"), "Library", "Application Support",
                              "Codex", "computer-use", VENDOR_SERVICE_SUBPATH)):
        if os.path.isdir(path):
            return path
    return bundled_component(SERVICE_IN_CUA_NODE)


def bundled_component(relative):
    """`<Codex app>/Contents/Resources/cua_node/<relative>`, from the first app that has it."""
    for app in codex_app_candidates():
        path = os.path.join(app, CUA_NODE_REL, relative)
        if os.path.exists(path):
            return path
    return None


def codex_app_candidates():
    out = []
    override = os.environ.get("CODEX_APP_PATH")
    if override and override.strip():
        out.append(override.strip())
    out.extend(CODEX_APP_CANDIDATES)
    out.extend(sorted(glob.glob("/Applications/*.app")))
    return out


def bundle_info(app_path):
    """A bundle's Info.plist as a dict; {} when it is missing or unreadable."""
    try:
        with open(os.path.join(app_path, "Contents", "Info.plist"), "rb") as fh:
            info = plistlib.load(fh)
    except Exception:
        return {}
    return info if isinstance(info, dict) else {}


def codex_app():
    """Return the path of the Codex desktop app (bundle id com.openai.codex)."""
    for path in codex_app_candidates():
        if bundle_info(path).get("CFBundleIdentifier") == CODEX_BUNDLE_ID:
            return path
    return None


def codex_cli_candidates():
    """Places `CodexCLIExecutableLocator` looks, plus our overrides."""
    out = []
    override = os.environ.get("CODEX_CLI")
    if override and override.strip():
        out.append(override.strip())
    for app in codex_app_candidates():
        out.extend([
            os.path.join(app, "Contents", "Resources", "codex-cli",
                         "CodexCLI.app", "Contents", "MacOS", "codex"),
            os.path.join(app, "Contents", "Resources", "codex"),
        ])
    return out


def find_codex_cli():
    """Locate the `codex` binary that supports `app-server --listen stdio://`.

    SkyComputerUseService spawns `<codex> app-server --listen stdio://` and
    resolves the binary from its own PATH (verified: it honours a shim placed
    earlier on PATH). Without a resolvable codex the child dies immediately and
    every request fails with `-10005 codex app-server exited before returning a
    response`. Supplying this path is what makes the desktop app unnecessary.
    """
    for path in codex_cli_candidates():
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    found = shutil.which("codex")
    return found or None


def codex_cli_dir():
    cli = find_codex_cli()
    return os.path.dirname(cli) if cli else None


# --------------------------------------------------------------------------
# Minimal TOML reader: only what ~/.codex/config.toml needs for us.
# --------------------------------------------------------------------------

def _strip_comment(line):
    out, quote, esc = [], None, False
    for ch in line:
        if esc:
            out.append(ch); esc = False; continue
        if ch == "\\" and quote:
            out.append(ch); esc = True; continue
        if quote:
            out.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in "\"'":
            quote = ch; out.append(ch); continue
        if ch == "#":
            break
        out.append(ch)
    return "".join(out).strip()


def _scalar(raw):
    raw = raw.strip()
    if not raw:
        return None
    if raw[0] in "\"'":
        quote = raw[0]
        end = raw.rfind(quote)
        if end > 0:
            return _unescape(raw[1:end]) if quote == '"' else raw[1:end]
        return raw[1:]
    if raw in ("true", "false"):
        return raw == "true"
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        pass
    if raw.startswith("[") and raw.endswith("]"):
        inner = raw[1:-1].strip()
        if not inner:
            return []
        return [_scalar(part) for part in _split_list(inner)]
    return raw


def _unescape(text):
    """Decode a TOML basic string's escapes without mangling non-ASCII text.

    TOML's escapes are a superset of JSON's; anything JSON rejects is kept as-is.
    """
    if "\\" not in text:
        return text
    try:
        return json.loads('"%s"' % text)
    except ValueError:
        return text


def _split_list(inner):
    parts, depth, cur, quote = [], 0, [], None
    for ch in inner:
        if quote:
            cur.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in "\"'":
            quote = ch; cur.append(ch); continue
        if ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(cur)); cur = []
            continue
        cur.append(ch)
    if cur:
        parts.append("".join(cur))
    return parts


def read_toml(path):
    """Parse the subset of TOML used by Codex config files."""
    data, section = {}, None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return data
    for raw in lines:
        line = _strip_comment(raw)
        if line.startswith("["):
            section = line.strip("[]").strip()
            if line.startswith("[["):
                data.setdefault(section, [])
            else:
                _toml_table(data, section)
        elif "=" in line:
            key, _, value = line.partition("=")
            _toml_table(data, section)[key.strip().strip('"')] = _scalar(value)
    return data


def _toml_table(data, section):
    """The table a key under `section` belongs to (created on demand).

    Keys inside an array of tables (`[[name]]`) land in a throwaway dict: none
    of them are needed here, and the reader must not crash on them.
    """
    node = data
    for part in (section.split(".") if section else []):
        node = node.setdefault(part.strip('"'), {}) if isinstance(node, dict) else {}
    return node if isinstance(node, dict) else {}


def get_toml(data, dotted, default=None):
    node = data
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return default
        node = node[part]
    return node


def node_repl_command():
    """Resolve the node_repl binary and its environment.

    Preference order: the vendored copy, an explicit override, ~/.codex/config.toml
    (authoritative for the exact env Codex uses), then bundled paths.
    """
    command, env = _vendored_node_repl()
    if command is None:
        command = (os.environ.get("CODEX_NODE_REPL") or "").strip() or None
    if command is None:
        command, env = _configured_node_repl()
    if command is None:
        command = bundled_component(os.path.join("bin", "node_repl"))
    # Keep the caller's CODEX_HOME override available to the runtime.
    env.setdefault("CODEX_HOME", codex_home())
    return command, env


def _vendored_node_repl():
    command = vendored_bin("node_repl")
    node = vendored_bin("node") if command else None
    return command, ({"NODE_REPL_NODE_PATH": node} if node else {})


def _configured_node_repl():
    """node_repl as registered in ~/.codex/config.toml, with its env."""
    cfg = read_toml(os.path.join(codex_home(), "config.toml"))
    command = get_toml(cfg, "mcp_servers.node_repl.command")
    if not command or not os.path.isfile(str(command)):
        return None, {}
    env = get_toml(cfg, "mcp_servers.node_repl.env")
    env = env if isinstance(env, dict) else {}
    return str(command), {k: str(v) for k, v in env.items()
                          if isinstance(v, (str, int, float))}


# --------------------------------------------------------------------------
# Local state (policy, approvals, audit)
# --------------------------------------------------------------------------

def state_dir():
    override = os.environ.get("CUA_MCP_STATE_DIR")
    if override and override.strip():
        path = os.path.expanduser(override.strip())
        os.makedirs(path, exist_ok=True)
        return path
    candidates = [
        os.path.join(os.path.expanduser("~"), ".config", "codex-computer-use"),
        os.path.join(os.path.expanduser("~"), ".cache", "codex-computer-use"),
        os.path.join(tempfile.gettempdir(), "codex-computer-use"),
    ]
    for path in candidates:
        try:
            os.makedirs(path, exist_ok=True)
            return path
        except OSError:
            continue
    return candidates[-1]


def policy_path():
    return os.environ.get("CUA_MCP_POLICY") or os.path.join(state_dir(), "policy.json")


DEFAULT_POLICY = {
    "mode": "allowlist",
    "allow": [],
    "deny": [],
    # "ask" mode asks through a native dialog ("dialog") or, when the MCP client can,
    # through elicitation ("client"); unanswered dialogs refuse after `timeout` seconds.
    # A plain yes lasts `temporary_minutes`; "always" lasts for good.
    "approvals": {"persist": True, "prompt": "dialog", "timeout": 120, "temporary_minutes": 30},
    "audit": {"enabled": True, "path": None},
    "screenshots": "image",
    # The CLI writes each screenshot to <state>/screenshots; only the newest this
    # many stay there. 0 keeps every one.
    "screenshots_keep": 50,
    "screen_deny": [],
    # Sites the browser tools may touch, by host: "read" for page text, "write" for
    # claiming, clicking and navigating (write implies read); "deny" always wins.
    "browser": {"read": [], "write": [], "deny": []},
}
BROWSER_LISTS = ("read", "write", "deny")


def load_policy():
    policy = copy.deepcopy(DEFAULT_POLICY)
    path = policy_path()
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                user = json.load(fh)
            if isinstance(user, dict):
                for key, value in user.items():
                    if key in ("audit", "approvals") and isinstance(value, dict):
                        policy[key].update(value)
                    else:
                        policy[key] = value
        except Exception as exc:  # malformed policy must not silently open up
            raise SystemExit("codex-computer-use: cannot read policy %s: %s" % (path, exc))
    mode = str(policy.get("mode", "allowlist")).lower()
    if mode not in ("allowlist", "ask", "open"):
        raise SystemExit("codex-computer-use: policy.mode must be allowlist|ask|open, got %r" % mode)
    policy["mode"] = mode
    for key in ("allow", "deny", "screen_deny"):
        value = policy.get(key) or []
        policy[key] = [str(v) for v in value] if isinstance(value, list) else []
    screenshots = str(policy.get("screenshots", "image")).lower()
    policy["screenshots"] = screenshots if screenshots in ("image", "text", "both", "off") else "image"
    policy["screenshots_keep"] = _screenshots_keep(policy.get("screenshots_keep"))
    policy["browser"] = _browser_rules(policy.get("browser"))
    policy["approvals"] = _approval_rules(policy["approvals"])
    return policy


def _screenshots_keep(value):
    """`screenshots_keep` as a count of zero or more; anything else stops startup."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise SystemExit("codex-computer-use: policy.screenshots_keep must be a whole "
                         "number of screenshots to keep (0 keeps all), got %r" % (value,))
    return value


def _approval_rules(value):
    """`approvals` with a known prompt, a timeout of 10..600 seconds and a temporary
    approval of 1..1440 minutes."""
    if not isinstance(value, dict):
        raise SystemExit("codex-computer-use: policy.approvals must be an object")
    prompt = str(value.get("prompt") or "dialog").lower()
    if prompt not in ("dialog", "client"):
        raise SystemExit("codex-computer-use: policy.approvals.prompt must be dialog|client, "
                         "got %r" % prompt)
    return dict(value, persist=bool(value.get("persist", True)), prompt=prompt,
                timeout=_bounded(value, "timeout", 120, 10, 600),
                temporary_minutes=_bounded(value, "temporary_minutes", 30, 1, 1440))


def _bounded(section, key, default, low, high):
    try:
        number = int(section.get(key, default))
    except (TypeError, ValueError):
        raise SystemExit("codex-computer-use: policy.approvals.%s must be a whole number" % key)
    return min(max(number, low), high)


def _browser_rules(value):
    """The `browser` section as lower-case host patterns; a wrong shape stops startup."""
    value = {} if value is None else value
    if not isinstance(value, dict):
        raise SystemExit("codex-computer-use: policy.browser must be an object with "
                         "read/write/deny lists")
    rules = {}
    for name in BROWSER_LISTS:
        entries = value.get(name) or []
        if not isinstance(entries, list):
            raise SystemExit("codex-computer-use: policy.browser.%s must be a list of "
                             "host names" % name)
        rules[name] = [p for p in dict.fromkeys(_host_pattern(e) for e in entries) if p]
    return rules


def _host_pattern(entry):
    """`GitHub.com`, `https://github.com/x` and `github.com.` all mean `github.com`."""
    text = str(entry).strip().lower()
    if "://" in text:
        text = urllib.parse.urlsplit(text).hostname or ""
    return text.strip(".")


def approvals_path():
    return os.path.join(state_dir(), "approvals.json")


def load_approvals():
    try:
        with open(approvals_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def approval_active(value):
    """A stored approval: "accepted" holds for good, {"until": epoch} until that moment."""
    if value == "accepted":
        return True
    if not isinstance(value, dict):
        return False
    try:
        return float(value.get("until", 0)) > time.time()
    except (TypeError, ValueError):
        return False


def save_approval(key, decision):
    """Record "accepted" or {"until": epoch} for `key`, dropping expired temporary ones."""
    data = {k: v for k, v in load_approvals().items()
            if not isinstance(v, dict) or approval_active(v)}
    data[key] = decision
    tmp = approvals_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, sort_keys=True)
    os.replace(tmp, approvals_path())


def audit_path(policy):
    configured = (policy.get("audit") or {}).get("path")
    return configured or os.path.join(state_dir(), "audit.jsonl")


# Past this size the audit log moves to `<path>.1`, replacing the previous one, so
# it stops growing at roughly twice this.
AUDIT_MAX_BYTES = 1024 * 1024


def audit(policy, record):
    """Append one record, stamped with the current UTC time."""
    if not (policy.get("audit") or {}).get("enabled", True):
        return
    record = dict(record, ts=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    path = audit_path(policy)
    try:
        line = json.dumps(record, ensure_ascii=False, sort_keys=True)
        roll_over(path, AUDIT_MAX_BYTES)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def roll_over(path, limit):
    """Move a file that has outgrown `limit` bytes to `<path>.1`. A failure leaves it
    growing, which beats losing the record about to be written."""
    try:
        if os.path.getsize(path) > limit:
            os.replace(path, path + ".1")
    except OSError:
        pass
'''

_SOURCES['lib/vendor_fetch.py'] = r'''#!/usr/bin/env python3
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
'''

_SOURCES['lib/guard.py'] = r'''"""Prerequisite guard: make the Computer Use service reachable and *usable*.

Three verified facts drive this module:

1. `SkyComputerUseService` spawns `codex app-server --listen stdio://` and
   resolves the binary from **its own PATH**. With no resolvable `codex`, that
   child dies instantly and every request that needs it fails with

       -10005 Computer Use server error -10005:
       codex app-server exited before returning a response

   `ping` keeps working, which is why the failure looks mysterious.

2. How the service is *launched* decides whether it has permissions. Launched by
   launchd it is its own TCC "responsible process" and Accessibility / Screen
   Recording resolve to `com.openai.sky.CUAService`. Launched as a child of an
   arbitrary process, TCC resolves to that host instead and UI calls fail with
   "Computer Use permissions are not granted".

3. `open --env` does not propagate a PATH into the service (confirmed by putting
   a logging shim on PATH and observing that it was never invoked), and neither
   does `launchctl setenv`. A LaunchAgent with `EnvironmentVariables` does.

So: a small LaunchAgent, started on demand, gives the service both the right
identity and the right PATH — and the Codex desktop app becomes unnecessary.
"""

import os
import plistlib
import shlex
import socket
import subprocess
import sys
import time

from . import config, vendor_fetch

AGENT_LABEL = "com.codex-computer-use.bridge"
# Labels used before the project dropped "-mcp" from its name. An upgrade must not
# leave a second agent behind, so installing or removing the agent retires these.
LEGACY_AGENT_LABELS = ("com.codex-computer-use-mcp.bridge",)


def _quiet(*_):
    pass


# --------------------------------------------------------------------------
# socket probing
# --------------------------------------------------------------------------

def socket_connectable(path=None, timeout=1.0):
    path = path or config.socket_path()
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(path)
        return True
    except OSError:
        return False
    finally:
        sock.close()


def wait_for_socket(deadline_s):
    """Poll until the socket accepts a connection. Short steps: a started service
    listens within a third of a second, and every CLI call waits here."""
    end = time.time() + deadline_s
    while time.time() < end:
        if socket_connectable():
            return True
        time.sleep(0.05)
    return False


# --------------------------------------------------------------------------
# process identity
# --------------------------------------------------------------------------

# The shim module, used when running from a source checkout rather than the
# bundled single file.
SHIM_ENTRY_SOURCE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                 "appserver_shim.py")


def shim_entry():
    """argv prefix the generated `codex` wrapper should exec.

    The single-file build re-enters itself and dispatches on `argv[1]`; a source
    checkout runs the shim module directly. Both accept `app-server --listen …`.
    """
    python = sys.executable or "python3"
    if config.SELF_PATH:
        return [python, config.SELF_PATH]
    if os.path.isfile(SHIM_ENTRY_SOURCE):
        return [python, SHIM_ENTRY_SOURCE]
    return None


def fetch_entry():
    """How the user should invoke this tool, for use inside hints.

    The bundled artifact is executable, so it is quoted as-is; a source checkout
    has no such file and is invoked through server.py.
    """
    if config.SELF_PATH:
        return shlex.quote(config.SELF_PATH)
    return "python3 server.py"


def fetch_vendor_hint():
    """The remedy to show when no vendored runtime is present.

    This is the first-run experience on a machine without Codex: the tool can
    still fall back to components installed by Codex, but if there are none the
    user has to obtain a runtime. Point at the exact command instead of leaving
    them to read the README.
    """
    return ("No vendored runtime found; will fall back to Codex components "
            "installed on this Mac.\n"
            "  To fetch a verified runtime from OpenAI's distribution feed:\n"
            "    %s --fetch-vendor" % fetch_entry())


def shim_dir(log=None):
    """Directory holding an executable `codex` to put on the service's PATH.

    The wrapper is generated next to our state so the project ships no launcher
    of its own: `SkyComputerUseService` finds `codex` on PATH and gets the shim.
    """
    override = os.environ.get("CUA_SHIM_DIR")
    if override and os.path.isfile(os.path.join(override, "codex")):
        return override
    entry = shim_entry()
    if not entry:
        return None
    out = os.path.join(config.state_dir(), "bin")
    body = ("#!/bin/bash\n"
            "# Generated by codex-computer-use: gives SkyComputerUseService a\n"
            "# `codex` that speaks the app-server protocol it expects. Do not edit.\n"
            "exec %s \"$@\"\n" % " ".join(shlex.quote(part) for part in entry))
    try:
        _write_script(os.path.join(out, "codex"), body, log or _quiet)
        return out
    except OSError as exc:
        (log or _quiet)("could not generate a codex wrapper: %s" % exc)
        return None


def _write_script(path, body, log):
    """Write an executable script, touching the file only when it changed."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            if fh.read() == body:
                return
    except OSError:
        pass
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(body)
    os.chmod(path, 0o755)
    log("generated %s" % path)


def appserver_backend():
    """Which `codex` the service will find: our shim, or the real CLI."""
    mode = (os.environ.get("CUA_APPSERVER") or "shim").strip().lower()
    if mode == "codex":
        return "codex"
    directory = shim_dir()
    if directory and os.path.isfile(os.path.join(directory, "codex")):
        return "shim"
    return "codex"


def _launchctl_names():
    try:
        return subprocess.run(
            ["launchctl", "print", _domain()],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20,
        ).stdout.decode("utf-8", "replace")
    except Exception:
        return ""


def codex_app_running():
    """True when the Codex desktop app appears in the user's launchd domain."""
    names = _launchctl_names()
    if "application.%s." % config.CODEX_BUNDLE_ID in names:
        return True
    if "\t%s" % config.CODEX_BUNDLE_ID in names:
        return True
    app = config.codex_app()
    if not app:
        return False
    try:
        return subprocess.run(
            ["pgrep", "-f", os.path.join(app, "Contents", "MacOS")],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10).returncode == 0
    except Exception:
        return False


def service_pids():
    try:
        out = subprocess.run(
            ["pgrep", "-f", "Codex Computer Use.app/Contents/MacOS/SkyComputerUseService"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10).stdout
        return [int(x) for x in out.split()]
    except Exception:
        return []


def service_binary():
    return os.path.join(config.cua_service_app(), "Contents", "MacOS",
                        "SkyComputerUseService")


# The service's PATH after our own entries. Fixed on purpose: taking the caller's
# PATH made the LaunchAgent differ per caller (MCP host vs shell), and every
# difference rewrote the plist and restarted the service.
SERVICE_BASE_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"


def service_env():
    """Environment the service needs: a `codex` on PATH plus CODEX_HOME.

    Our generated shim directory goes first, so `SkyComputerUseService` spawns the
    shim instead of the real ~314 MB CLI. The real CLI directory is still appended
    so `CUA_APPSERVER=codex` keeps working.
    """
    env = dict(os.environ)
    base = SERVICE_BASE_PATH
    parts = []
    if appserver_backend() == "shim":
        directory = shim_dir()
        if directory:
            parts.append(directory)
    cli_dir = config.codex_cli_dir()
    if cli_dir:
        parts.append(cli_dir)
    env["PATH"] = os.pathsep.join(parts + [base]) if parts else base
    env.setdefault("CODEX_HOME", config.codex_home())
    return env


# --------------------------------------------------------------------------
# LaunchAgent management
# --------------------------------------------------------------------------

def agent_plist_path(label=AGENT_LABEL):
    return os.path.join(os.path.expanduser("~"), "Library", "LaunchAgents",
                        label + ".plist")


# Environment the service (and the shim it spawns) may need from us.
FORWARDED_ENV = (
    "PATH", "CODEX_HOME",
    "CUA_APPSERVER",            # shim | codex
    "CUA_SHIM_AUTH",            # unauthenticated | passthrough
    "CUA_SHIM_AUTH_METHOD",
    "CUA_SHIM_DEBUG",
    "CODEX_CLI",                # only used when CUA_APPSERVER=codex
    "CUA_MCP_STATE_DIR",
)


# Whole seconds launchd keeps between two starts of the service. Its default is 10
# and 1 is the floor: a 0 in the plist is still reported as `minimum runtime = 1`.
SERVICE_THROTTLE_S = 1
# How long a started service gets to open its socket before it is replaced. It
# normally listens within a third of a second.
STARTUP_GRACE_S = 10


def agent_plist_bytes():
    env = service_env()
    forwarded = {key: env[key] for key in FORWARDED_ENV if env.get(key)}
    payload = {
        "Label": AGENT_LABEL,
        "ProgramArguments": [service_binary()],
        "EnvironmentVariables": forwarded,
        "RunAtLoad": False,
        "KeepAlive": False,
        "ProcessType": "Interactive",
        # The service exits with its last client, so every CLI call starts it again.
        # With launchd's default of 10 seconds between starts, `kickstart` blocks for
        # the rest of that window and back-to-back calls take 15-21 seconds each.
        "ThrottleInterval": SERVICE_THROTTLE_S,
    }
    return plistlib.dumps(payload)


def _read_bytes(path):
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except OSError:
        return None


def agent_installed():
    return _read_bytes(agent_plist_path()) == agent_plist_bytes()


def _domain():
    return "gui/%d" % os.getuid()


def _agent_target():
    return "%s/%s" % (_domain(), AGENT_LABEL)


def agent_loaded():
    try:
        return subprocess.run(
            ["launchctl", "print", _agent_target()],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15).returncode == 0
    except Exception:
        return False


def _launchctl(*args):
    try:
        return subprocess.run(["launchctl"] + list(args),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    except Exception:
        return None


def _launchctl_failure(result, verb):
    """None when a launchctl call succeeded, else why it did not."""
    if result is not None and result.returncode == 0:
        return None
    detail = result.stderr.decode("utf-8", "replace").strip() if result else "launchctl failed"
    return "launchctl %s failed: %s" % (verb, detail)


# --------------------------------------------------------------------------
# vendored runtime installation
# --------------------------------------------------------------------------

def install_vendor(destination=None, log=None, force=False):
    """Copy the runtime into `destination` (default ~/.codex-computer-use/vendor/macos).

    The source is another vendor tree when one exists, else the installed Codex
    app. Copying and verification are vendor_fetch's, so `--install-vendor` and
    `--fetch-vendor` check the same signatures and team identifier.
    """
    log = log or _quiet
    destination = os.path.abspath(os.path.expanduser(destination or config.VENDOR_HOME_TREE))
    target_app = os.path.join(destination, config.VENDOR_SERVICE_SUBPATH)
    if os.path.isdir(target_app) and not force:
        return False, "%s already exists; pass --force to replace it" % target_app
    origin, service, bin_dir = _install_source(destination)
    missing = _missing_pieces(service, bin_dir)
    if missing:
        return False, ("no usable runtime to copy from (missing: %s).\n"
                       "  Install Codex, or point CUA_VENDOR_DIR at an existing tree."
                       % ", ".join(missing))
    log("installing from %s" % origin)
    try:
        vendor_fetch.install_tree(service, bin_dir, destination, log)
        ok, report = vendor_fetch.verify_tree(destination, log)
    except Exception as exc:
        return False, "install failed: %s" % exc
    if not ok:
        return False, "copied to %s but verification failed: %s" % (
            destination, "; ".join(report["errors"]))
    return True, "%s (signatures valid, team %s)" % (destination, vendor_fetch.EXPECTED_TEAM_ID)


def _install_source(destination):
    """(origin, service bundle, bin dir) to copy from; the last two may be None."""
    tree = config.vendor_dir(exclude=destination)
    if tree:
        return (tree, os.path.join(tree, config.VENDOR_SERVICE_SUBPATH),
                os.path.join(tree, "bin"))
    node_repl = config.bundled_component(os.path.join("bin", "node_repl"))
    return ("the installed Codex app", config.installed_service_app(),
            os.path.dirname(node_repl) if node_repl else None)


def _missing_pieces(service, bin_dir):
    missing = [] if service and os.path.isdir(service) else ["service bundle"]
    for name in ("node_repl", "node"):
        if not bin_dir or not os.path.isfile(os.path.join(bin_dir, name)):
            missing.append(name)
    return missing


def install_agent(log=None):
    """Write the LaunchAgent plist and (re)load it if anything changed."""
    log = log or _quiet
    _retire_legacy_agents(log)
    path = agent_plist_path()
    desired = agent_plist_bytes()
    changed = _read_bytes(path) != desired
    if changed:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as fh:
                fh.write(desired)
            log("installed LaunchAgent %s" % path)
        except OSError as exc:
            return False, "cannot write %s: %s" % (path, exc)
    if changed or not agent_loaded():
        _launchctl("bootout", _agent_target())
        failure = _launchctl_failure(_launchctl("bootstrap", _domain(), path), "bootstrap")
        if failure:
            return False, failure
    return True, path


def _retire_legacy_agents(log):
    """Unload and delete agents this project installed under an earlier label."""
    for label in LEGACY_AGENT_LABELS:
        path = agent_plist_path(label)
        if not os.path.isfile(path):
            continue
        _launchctl("bootout", "%s/%s" % (_domain(), label))
        try:
            os.remove(path)
            log("retired legacy LaunchAgent %s" % label)
        except OSError as exc:
            log("could not remove legacy LaunchAgent %s: %s" % (path, exc))


def kickstart_agent(kill=False):
    """Start the service through launchd; `kill` replaces an instance that is running.

    Plain `kickstart` is the default on purpose. launchd defers a start that comes
    within the throttle interval of the previous one, and `-k` then kills the very
    instance that deferred start produced, which defers the next one all over again:
    every back-to-back CLI call paid the throttle twice.
    """
    verb = ("kickstart", "-k") if kill else ("kickstart",)
    failure = _launchctl_failure(_launchctl(*(verb + (_agent_target(),))), "kickstart")
    return (False, failure) if failure else (True, "kickstarted")


def uninstall_agent(log=None):
    log = log or _quiet
    _retire_legacy_agents(log)
    _launchctl("bootout", _agent_target())
    path = agent_plist_path()
    if os.path.isfile(path):
        try:
            os.remove(path)
            log("removed %s" % path)
        except OSError as exc:
            return False, "could not remove %s: %s" % (path, exc)
    return True, "LaunchAgent removed"


# --------------------------------------------------------------------------
# service lifecycle
# --------------------------------------------------------------------------

def start_service(log=None):
    """Start the service through launchd so it keeps its own TCC identity."""
    log = log or _quiet
    binary = service_binary()
    if not os.path.isfile(binary):
        return False, ("service binary not found at %s\n  %s"
                       % (binary, fetch_vendor_hint()))
    _log_backend(log)
    ok, detail = install_agent(log=log)
    if ok:
        ok, detail = kickstart_agent()
        if ok:
            return True, "launched via LaunchAgent %s" % AGENT_LABEL
    log(detail)
    return _spawn_directly(binary, log)


def _log_backend(log):
    if appserver_backend() == "shim":
        log("app-server: bundled shim (%s/codex)" % shim_dir(log=log))
        return
    cli = config.find_codex_cli()
    if cli:
        log("app-server: real codex CLI %s" % cli)
    else:
        log("warning: CUA_APPSERVER=codex but no real codex CLI was found")


def _spawn_directly(binary, log):
    """Last resort: spawn the service ourselves.

    The app-server will work, but UI actions will be refused because TCC then
    attributes permissions to this host.
    """
    log_path = os.path.join(config.state_dir(), "service.log")
    try:
        with open(log_path, "ab") as fh:
            subprocess.Popen([binary], env=service_env(), cwd="/",
                             stdout=fh, stderr=fh, stdin=subprocess.DEVNULL,
                             start_new_session=True)
    except Exception as exc:
        return False, "could not launch %s: %s" % (binary, exc)
    log("warning: fell back to launching the service directly; Accessibility "
        "and Screen Recording may be attributed to this MCP host instead of "
        "the service")
    return True, "launched directly (degraded permissions)"


def stop_service(log=None):
    """Terminate every Computer Use service instance."""
    log = log or _quiet
    pids = service_pids()
    if not pids:
        return False
    log("stopping Computer Use service (pids: %s)" % ", ".join(str(p) for p in pids))
    for pid in pids:
        try:
            os.kill(pid, 15)
        except OSError:
            pass
    deadline = time.time() + 6
    while time.time() < deadline:
        if not service_pids():
            break
        time.sleep(0.3)
    for pid in service_pids():
        try:
            os.kill(pid, 9)
        except OSError:
            pass
    time.sleep(0.5)
    return True


def ensure_socket(log=None, wait_s=45):
    """Make sure something is listening on computeruse.sock."""
    log = log or _quiet
    if socket_connectable():
        return True, "socket already reachable"
    ok, detail = start_service(log=log)
    if not ok:
        return False, detail
    grace = min(wait_s, STARTUP_GRACE_S)
    if wait_for_socket(grace):
        return True, detail
    if wait_s > grace:
        # Running but deaf, which a plain kickstart leaves alone: replace it. This
        # fails harmlessly when launchd is not the one running the service.
        log("the service has not opened its socket after %ds; restarting it" % grace)
        kickstart_agent(kill=True)
        if wait_for_socket(wait_s - grace):
            return True, detail
    return False, (
        "socket %s did not accept a connection within %ds.\n"
        "  - Is the Codex desktop app installed (it ships SkyComputerUseService)?\n"
        "  - Is a `codex` CLI available? Set CODEX_CLI=/path/to/codex if not.\n"
        "  - No vendored runtime? Fetch one with:  %s --fetch-vendor\n"
        "  - Service output: %s"
        % (config.socket_path(), wait_s, fetch_entry(),
           os.path.join(config.state_dir(), "service.log"))
    )


def restart_service(log=None, wait_s=40):
    """Stop the service and bring it back through launchd.

    The Codex desktop app is left alone: if it owns the service we must not pull
    the rug out from under a running Codex session.
    """
    log = log or _quiet
    if codex_app_running():
        return False, ("the Codex desktop app is running and owns the Computer Use "
                       "service; refusing to restart it")
    stop_service(log=log)
    return ensure_socket(log=log, wait_s=wait_s)


# --------------------------------------------------------------------------
# diagnostics
# --------------------------------------------------------------------------

def preflight(log=None, wait_s=45):
    log = log or _quiet
    node_repl, repl_env = _require_node_repl()
    if not config.vendor_dir():
        log(fetch_vendor_hint())
    ok, detail = ensure_socket(log=log, wait_s=wait_s)
    if not ok:
        raise SystemExit("codex-computer-use: %s" % detail)
    return {
        "node_repl": node_repl,
        "node_repl_env": repl_env,
        "service": detail,
        "socket": config.socket_path(),
        "service_pids": service_pids(),
        "codex_cli": config.find_codex_cli() or "(not found - not needed with the shim)",
        "appserver_backend": appserver_backend(),
        "appserver_shim": shim_dir() or "(unavailable)",
        "vendor": config.vendor_dir() or "(none - using installed Codex components)",
        "codex_app": config.codex_app() or "(not found)",
        "codex_app_running": codex_app_running(),
        "launch_agent": agent_plist_path() if agent_installed() else "(not installed)",
        "cua_app": config.cua_service_app(),
    }


def _require_node_repl():
    node_repl, repl_env = config.node_repl_command()
    if node_repl and os.path.isfile(node_repl):
        return node_repl, repl_env
    raise SystemExit(
        "codex-computer-use: cannot find the signed `node_repl` runtime.\n"
        "  It ships inside the Codex desktop app. Install Codex, or point\n"
        "  CODEX_NODE_REPL at .../ChatGPT.app/Contents/Resources/cua_node/bin/node_repl\n"
        "  You can also fetch a runtime without Codex installed:\n"
        "    %s --fetch-vendor" % fetch_entry()
    )
'''

_SOURCES['lib/repl.py'] = r'''"""Client for the signed `node_repl` runtime that Codex ships.

`node_repl` is a stdio MCP server exposing a single `js` tool plus a persistent
JavaScript kernel. We use it as the privileged hop to `computeruse.sock`, because
the socket only authenticates peers whose code signature satisfies the service's
`SkyIPCRequirement`, and `node_repl` (OpenAI team 2DC432GLL2, application group
`2DC432GLL2.com.openai.sky.CUAService`) is such a peer.

Everything the kernel returns is JSON encoded as a string, so no structured
data crosses the eval boundary.
"""

import json
import os
import subprocess
import threading

from . import config

HERE = os.path.dirname(os.path.abspath(__file__))
BRIDGE_TEMPLATE = os.path.join(HERE, "bridge.js")

# The single-file build has no bridge.js on disk; it injects the source here.
BRIDGE_SOURCE = None


def bridge_source():
    if BRIDGE_SOURCE is not None:
        return BRIDGE_SOURCE
    with open(BRIDGE_TEMPLATE, "r", encoding="utf-8") as fh:
        return fh.read()


INITIALIZE = {
    "jsonrpc": "2.0",
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "codex-computer-use", "version": config.VERSION},
    },
}


class ReplError(RuntimeError):
    pass


class NodeRepl(object):
    def __init__(self, log=None, startup_timeout=60.0, env_override=None):
        self.log = log or (lambda *_: None)
        self.startup_timeout = startup_timeout
        self.env_override = env_override
        self.proc = None
        self._lock = threading.Lock()
        self._next_id = 0
        self._pending = {}
        self._ready = False

    # -- process lifecycle -------------------------------------------------

    @staticmethod
    def build_env(minimal=False):
        """Environment for `node_repl`.

        `CODEX_CLI_PATH` is dropped by default: when it is present node_repl
        spawns its JavaScript kernel under `sandbox-exec`, which cannot be
        nested inside another seatbelt sandbox (an agent that sandboxes its
        own subprocesses, for example). We never need the Codex CLI — only the
        `js` tool and `node:net`. Set CUA_MCP_KEEP_CODEX_CLI=1 to keep it.
        """
        _, extra = config.node_repl_command()
        merged = dict(os.environ)
        merged.update(extra)
        # An explicitly exported NODE_REPL_*/CODEX_HOME wins over config.toml, so
        # the runtime can be redirected (e.g. to a relocated copy) without
        # editing the user's Codex configuration.
        for key in list(extra):
            if key in os.environ and (key.startswith("NODE_REPL_") or key == "CODEX_HOME"):
                merged[key] = os.environ[key]
        merged.setdefault("CODEX_HOME", config.codex_home())
        if not os.environ.get("CUA_MCP_KEEP_CODEX_CLI"):
            merged.pop("CODEX_CLI_PATH", None)
        if minimal:
            merged = {k: v for k, v in merged.items()
                      if k.startswith("NODE_REPL_") or k == "CODEX_HOME"}
            merged.pop("NODE_REPL_TRUSTED_SERVICES", None)
        return merged

    def start(self):
        command, _ = config.node_repl_command()
        env = dict(self.env_override) if self.env_override else self.build_env()
        try:
            return self._spawn(command, env)
        except ReplError as exc:
            if self.env_override or not _is_sandbox_failure(exc):
                raise
            self.log("node_repl kernel died under sandbox-exec; retrying with a minimal env")
            self.close()
            return self._spawn(command, self.build_env(minimal=True))

    def _spawn(self, command, env):
        self.log("spawning node_repl: %s" % command)
        self.proc = subprocess.Popen(
            [command],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            bufsize=0,
        )
        threading.Thread(target=self._read_loop, args=(self.proc,), daemon=True).start()
        threading.Thread(target=self._drain_stderr, args=(self.proc,), daemon=True).start()

        response = self._request(INITIALIZE, timeout=self.startup_timeout)
        if "error" in response:
            raise ReplError("node_repl initialize failed: %s" % json.dumps(response["error"]))
        self._notify("notifications/initialized", {})
        self._install_bridge()
        self._ready = True
        return self

    def close(self):
        self._ready = False
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=5)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass

    def alive(self):
        return bool(self.proc) and self.proc.poll() is None

    # -- transport ---------------------------------------------------------

    @staticmethod
    def _drain_stderr(proc):
        """Read and discard, only so node_repl never blocks on a full pipe."""
        for _ in iter(proc.stderr.readline, b""):
            pass

    def _read_loop(self, proc):
        for raw in iter(proc.stdout.readline, b""):
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            key = msg.get("id")
            with self._lock:
                slot = self._pending.pop(key, None)
            if slot is not None:
                slot(msg)
        self._fail_pending(proc)

    def _fail_pending(self, proc):
        """node_repl is gone: wake every waiter now instead of at its timeout.

        `start()` may respawn on the same object, so a reader only fails the
        requests of the process it was reading from.
        """
        with self._lock:
            if proc is not self.proc:
                return
            slots = list(self._pending.values())
            self._pending.clear()
        for slot in slots:
            slot({"error": {"message": "node_repl exited before answering"}})

    def _write(self, payload):
        if not self.alive():
            raise ReplError("node_repl is not running")
        data = (json.dumps(payload) + "\n").encode("utf-8")
        self.proc.stdin.write(data)
        self.proc.stdin.flush()

    def _notify(self, method, params):
        try:
            self._write({"jsonrpc": "2.0", "method": method, "params": params})
        except Exception:
            pass

    def _request(self, payload, timeout=60.0):
        with self._lock:
            self._next_id += 1
            request_id = self._next_id
            event = threading.Event()
            box = {}
            self._pending[request_id] = lambda msg: (box.update(msg), event.set())
        payload = dict(payload)
        payload["id"] = request_id
        self._write(payload)
        if not event.wait(timeout):
            with self._lock:
                self._pending.pop(request_id, None)
            raise ReplError("node_repl request timed out after %.0fs: %s"
                            % (timeout, payload.get("method")))
        return box

    # -- bridge ------------------------------------------------------------

    def _install_bridge(self):
        source = bridge_source()
        # The placeholder is already quoted in the template, so substitute the
        # whole literal rather than nesting another pair of quotes.
        source = source.replace('"__SOCKET_PATH__"', _js_string(config.socket_path()))
        source = source.replace('"__API_VERSION__"', _js_string(config.API_VERSION))
        result = self._eval(source, timeout=60.0, title="install Computer Use bridge")
        if "bridge-ready" not in result:
            raise ReplError("bridge install failed: %s" % result[:400])

    def _eval(self, code, timeout=60.0, title="computer use"):
        response = self._request({
            "jsonrpc": "2.0",
            "method": "tools/call",
            "params": {
                "name": "js",
                "arguments": {
                    "code": code,
                    "title": (title or "computer use")[:80],
                    "timeout_ms": int(min(max(timeout * 1000.0, 1000.0), 600000.0)),
                },
            },
        }, timeout=timeout + 30.0)
        if "error" in response:
            raise ReplError("node_repl eval error: %s" % json.dumps(response["error"])[:400])
        result = response.get("result") or {}
        parts = []
        for block in result.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text") or "")
        text = "\n".join(parts)
        if result.get("isError"):
            raise ReplError("node_repl tool failed: %s" % text[:400])
        return text

    # -- public API --------------------------------------------------------

    def eval(self, code, timeout=60.0, title="js"):
        """Run JavaScript in the kernel and return whatever it wrote."""
        return self._eval(code, timeout=timeout, title=title)

    def ping(self, timeout=8.0):
        return self._json_call("pingJson", [int(timeout * 1000)], timeout)

    def request(self, request_type, payload, timeout=120.0):
        return self._json_call(
            "callJson",
            [_js_string(request_type), _js_string(json.dumps(payload or {})), int(timeout * 1000)],
            timeout,
        )

    def _json_call(self, method, args, timeout):
        if not self._ready and method != "pingJson":
            raise ReplError("node_repl bridge is not installed")
        code = "nodeRepl.write(await globalThis.__cua.%s(%s))" % (
            method, ", ".join(str(a) for a in args))
        text = self._eval(code, timeout=timeout, title="cua %s" % method)
        try:
            return json.loads(text)
        except ValueError:
            raise ReplError("bridge returned non-JSON: %s" % text[:400])


def _js_string(value):
    """Encode a Python string as a JS string literal."""
    return json.dumps(str(value))


def _is_sandbox_failure(exc):
    text = str(exc)
    return ("kernel exited unexpectedly" in text
            or "macos_sandbox_failed" in text
            or "trusted Node process exited unexpectedly" in text)
'''

_SOURCES['lib/dialog.py'] = r'''"""Native macOS approval dialog for the local policy's "ask" mode.

MCP elicitation only reaches the user in clients that implement it, and a CLI call has
no client at all; a system dialog works either way. It runs in `osascript`, its default
button is "Deny" (a stray Return or Esc never approves), and it gives up into a refusal
after a timeout. While it is open a lock file makes every cua.py process refuse to act,
so an agent cannot use these tools to click its own approval.
"""

import contextlib
import json
import os
import subprocess
import time

DENY, TEMPORARY, ALWAYS, TIMEOUT, UNAVAILABLE = (
    "deny", "temporary", "always", "timeout", "unavailable")

# Per user, and independent of CUA_MCP_STATE_DIR, so every cua.py process sees it.
LOCK_PATH = os.path.join(os.path.expanduser("~"), "Library", "Caches", "codex-computer-use",
                         "approval.lock")

TEXTS = {
    "zh": {
        "title": "Codex Computer Use 授权",
        "buttons": ("拒绝", "允许 %s", "始终允许"),
        "minutes": ("%d 分钟", "%d 分钟"),
        "hours": ("%d 小时", "%d 小时"),
        "app": "AI 想通过 Computer Use 操作「%(name)s」（%(id)s）。",
        "read": "AI 想读取网站 %(host)s 的页面内容。",
        "write": "AI 想在网站 %(host)s 上点击、跳转或占用标签页（也包括读取页面）。",
        "risk": "风险等级：%s",
        "footer": ("「允许 %s」期间不再询问这一项（命令行调用和其他会话也算）；"
                   "「始终允许」会一直记住。弹窗期间所有操作都会暂停。"),
    },
    "en": {
        "title": "Codex Computer Use approval",
        "buttons": ("Deny", "Allow for %s", "Always allow"),
        "minutes": ("%d minute", "%d minutes"),
        "hours": ("%d hour", "%d hours"),
        "app": "An AI agent wants to control \"%(name)s\" (%(id)s) through Computer Use.",
        "read": "An AI agent wants to read pages on %(host)s.",
        "write": ("An AI agent wants to click, navigate or hold tabs on %(host)s "
                  "(reading pages included)."),
        "risk": "Risk level: %s",
        "footer": ("\"Allow for %s\" stops the asking for that long (CLI calls and other "
                   "sessions included); \"Always allow\" is kept for good. Nothing runs "
                   "while this is open."),
    },
}

# argv: message, title, deny, allow once, always allow, seconds before giving up.
SCRIPT = (
    "on run argv",
    "activate",
    "set reply to display dialog (item 1 of argv) with title (item 2 of argv)"
    " buttons {item 3 of argv, item 4 of argv, item 5 of argv}"
    " default button 1 cancel button 1 with icon caution"
    " giving up after ((item 6 of argv) as integer)",
    "if gave up of reply then return \"gave-up\"",
    "return button returned of reply",
    "end run",
)

_language = None


def language():
    """Return "zh" when the macOS UI language is Chinese, else "en" (read once)."""
    global _language
    if _language is None:
        try:
            out = subprocess.run(["defaults", "read", "-g", "AppleLanguages"],
                                 capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            out = ""
        first = next((ln.strip(' ",') for ln in out.splitlines() if ln.strip(' ",()')), "")
        _language = "zh" if first.lower().startswith("zh") else "en"
    return _language


def duration(minutes):
    """"30 分钟" / "2 hours": whole hours when they divide evenly."""
    words = TEXTS[language()]
    count, unit = (minutes // 60, "hours") if minutes % 60 == 0 else (minutes, "minutes")
    return words[unit][count != 1] % count


def buttons(minutes):
    deny, temporary, always = TEXTS[language()]["buttons"]
    return deny, temporary % duration(minutes), always


def message(subject, minutes=30):
    """Dialog text for a subject: {"kind": "app", "name", "id", "warning", "risk"} or
    {"kind": "read" | "write", "host"}."""
    words = TEXTS[language()]
    lines = [words[subject["kind"]] % subject]
    if subject.get("warning"):
        lines.append(str(subject["warning"]))
    if subject.get("risk"):
        lines.append(words["risk"] % subject["risk"])
    return "\n".join(lines + ["", words["footer"] % duration(minutes)])


def ask(text, timeout=120, minutes=30):
    """DENY, TEMPORARY, ALWAYS, TIMEOUT or UNAVAILABLE, from a system dialog."""
    labels = buttons(minutes)
    argv = ["osascript"]
    for line in SCRIPT:
        argv += ["-e", line]
    argv += [text, TEXTS[language()]["title"]] + list(labels) + [str(int(timeout))]
    with _pending(timeout):
        try:
            done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout + 30)
        except (OSError, subprocess.SubprocessError):
            return UNAVAILABLE
    return _answer(done.returncode, done.stdout, done.stderr, labels)


def _answer(code, out, err, labels):
    if code != 0:
        # -128 is "User canceled": the Deny button doubles as the cancel button.
        return DENY if "-128" in (err or "") else UNAVAILABLE
    reply = (out or "").strip()
    if reply == "gave-up":
        return TIMEOUT
    return {labels[1]: TEMPORARY, labels[2]: ALWAYS}.get(reply, DENY)


@contextlib.contextmanager
def _pending(timeout):
    os.makedirs(os.path.dirname(LOCK_PATH), exist_ok=True)
    with open(LOCK_PATH, "w", encoding="utf-8") as fh:
        json.dump({"pid": os.getpid(), "until": time.time() + timeout + 60}, fh)
    try:
        yield
    finally:
        try:
            os.remove(LOCK_PATH)
        except OSError:
            pass


def pending():
    """True while another live process is showing an approval dialog."""
    try:
        with open(LOCK_PATH, "r", encoding="utf-8") as fh:
            lock = json.load(fh)
        pid, until = int(lock["pid"]), float(lock["until"])
    except (OSError, ValueError, KeyError, TypeError):
        return False
    if pid == os.getpid() or time.time() > until:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True  # alive, but owned by someone else
    return True
'''

_SOURCES['lib/policy.py'] = r'''"""Local authorisation layer.

Codex gates every app behind two things: a service-side policy decision
(`ComputerUseIPCAppPolicyRequest`, which reflects org/OS policy) and a
host-driven approval prompt delivered through Codex's own elicitation API.
We replace the second half, because a generic MCP host does not have
`nodeRepl.createElicitation`.

Resolution order for every app-scoped tool call:

  1. service policy  -> "forbidden"/"denied" is always fatal
  2. local deny list -> fatal
  3. local allow list, or a remembered approval -> allow
  4. mode "open" -> allow
  5. mode "ask"  -> ask the user: a native dialog (lib/dialog.py), or MCP
     elicitation when `approvals.prompt` is "client" and the client supports it
  6. mode "allowlist" (default) -> refuse with instructions

Browser tools are judged per site instead, against the policy's `browser` section
(see the end of this module).
"""

import time
import urllib.parse

from . import config, dialog

POLICY_REQUEST = "ComputerUseIPCAppPolicyRequest"
BROWSER_TARGET = "browser"


class Denied(Exception):
    """Raised when an app must not be driven."""


def resolve_target(repl, app, timeout=60.0):
    """Ask the service about an app: identity, path, risk, policy decision."""
    reply = repl.request(POLICY_REQUEST, {"app": app}, timeout=timeout)
    if not reply.get("ok"):
        raise Denied("Computer Use service could not resolve app %r: %s"
                     % (app, reply.get("error") or reply))
    result = reply.get("result")
    if not isinstance(result, dict) or not isinstance(result.get("target"), dict):
        raise Denied("Computer Use service returned no target for app %r" % app)
    target = result["target"]
    decision = str(result.get("decision") or "").lower()
    if decision == "denied":
        raise Denied("Computer Use is blocked from using %r by your organization's policy."
                     % target.get("bundleIdentifier"))
    if decision == "forbidden":
        raise Denied("Computer Use is not allowed to use %r for safety reasons."
                     % target.get("bundleIdentifier"))
    return {
        "bundle_id": target.get("bundleIdentifier") or "",
        "display_name": target.get("displayName") or app,
        "app_path": target.get("appPath") or None,
        "risk": target.get("risk"),
        "warning": target.get("warningSubtitle"),
        "decision": decision or "allowed",
    }


def _matches(entries, target, app):
    keys = {target["bundle_id"].lower(), target["display_name"].lower(), str(app).lower()}
    for entry in entries:
        if entry.lower() in keys:
            return True
    return False


def authorize(policy, target, app, elicitation=None):
    """Return the app identifier that should be handed to the service.

    `elicitation` is a callable(message, schema) -> dict or None, passed only when
    the client can be prompted; it is used instead of the native dialog when the
    policy's `approvals.prompt` is "client".
    """
    _refuse_while_prompting()
    bundle = target["bundle_id"] or str(app)
    grant = target["app_path"] or bundle
    if _matches(policy["deny"], target, app):
        raise Denied("%s is on the local deny list (%s)." % (target["display_name"],
                                                            config.policy_path()))
    if _preapproved(policy, target, app, bundle) or policy["mode"] == "open":
        return grant
    if policy["mode"] == "ask":
        subject = {"kind": "app", "name": target["display_name"], "id": bundle,
                   "warning": target.get("warning"), "risk": target.get("risk")}
        _ask(policy, elicitation, subject, "use %s" % target["display_name"], bundle)
        return grant
    raise Denied(_refusal(target, bundle))


def _preapproved(policy, target, app, bundle):
    """On the local allow list, or approved earlier and still in force."""
    return _matches(policy["allow"], target, app) or (bool(bundle) and _remembered(policy, bundle))


def _remembered(policy, key, approvals=None):
    """Approved for good or for a while that has not run out, here or in approvals.json."""
    approvals = config.load_approvals() if approvals is None else approvals
    grants = (policy.get("_session_approvals", {}).get(key), approvals.get(key))
    return any(config.approval_active(grant) for grant in grants)


def _refuse_while_prompting():
    """Nothing runs while an approval dialog is open, so nothing can click it."""
    if dialog.pending():
        raise Denied("An approval dialog is waiting for the user; nothing runs until it is "
                     "answered. Wait for the user instead of retrying.")


def _ask(policy, elicitation, subject, what, key):
    """Ask the user; a yes lasts `temporary_minutes`, "always" for good.

    Both are kept in memory and, unless `persist` is off, in approvals.json, so every
    later process (each CLI call is one) honours them too.
    """
    rules = policy["approvals"]
    answer = _answer(policy, elicitation, dialog.message(subject, rules["temporary_minutes"]))
    config.audit(policy, {"event": "approval", "target": key, "answer": answer})
    if answer not in (dialog.TEMPORARY, dialog.ALWAYS):
        raise Denied(_not_approved(answer, what, rules["timeout"]))
    grant = "accepted"
    if answer == dialog.TEMPORARY:
        grant = {"until": int(time.time() + rules["temporary_minutes"] * 60)}
    policy.setdefault("_session_approvals", {})[key] = grant
    if rules["persist"]:
        config.save_approval(key, grant)


def _answer(policy, elicitation, text):
    rules = policy["approvals"]
    if rules["prompt"] == "client" and elicitation is not None:
        return _elicit(elicitation, text)
    return dialog.ask(text, timeout=rules["timeout"], minutes=rules["temporary_minutes"])


def _not_approved(answer, what, timeout):
    if answer == dialog.TIMEOUT:
        return "Nobody answered the approval dialog within %ds, so Computer Use may not %s." % (
            timeout, what)
    if answer == dialog.UNAVAILABLE:
        return ("Computer Use could not show an approval dialog here, so it may not %s. "
                "Add it to the allow lists in %s instead." % (what, config.policy_path()))
    return "The user did not approve Computer Use to %s." % what


def _refusal(target, bundle):
    return ("Computer Use is in allowlist mode and %s (%s) is not allowed.\n"
            "  Add %r to \"allow\" in %s, or switch \"mode\" to \"ask\" to be asked each time."
            % (target["display_name"], bundle, bundle, config.policy_path()))


def _elicit(elicitation, text):
    """The same question through MCP elicitation: TEMPORARY, ALWAYS or DENY."""
    schema = {
        "type": "object",
        "properties": {
            "approve": {"type": "boolean", "title": "Allow",
                        "description": "Permit Computer Use to do this for a while."},
            "remember": {"type": "boolean", "title": "Always allow",
                         "description": "Keep the approval for good instead."},
        },
        "required": ["approve"],
    }
    try:
        result = elicitation(text, schema)
    except Exception:
        return dialog.UNAVAILABLE
    if not isinstance(result, dict) or str(result.get("action", "")).lower() != "accept":
        return dialog.DENY
    content = result.get("content") or {}
    if not content.get("approve"):
        return dialog.DENY
    return dialog.ALWAYS if content.get("remember") else dialog.TEMPORARY


# --------------------------------------------------------------------------
# browser: per-site read/write access
#
# The service knows nothing about browsers, so the local policy is the only gate.
# Its `browser` section lists hosts: "read" lets the tools read page text, "write"
# also lets them claim a tab, click and navigate, "deny" always wins. A pattern
# covers the host and its subdomains (`github.com` covers `gist.github.com`); `*`
# covers every site. `"browser"` in the top-level `deny` switches the tools off.
# --------------------------------------------------------------------------

BROWSER_VERBS = {"read": "read pages on", "write": "click and navigate on"}


def url_host(url):
    """Lower-case host of an http(s) URL; "" for anything else (about:blank, chrome://)."""
    try:
        parts = urllib.parse.urlsplit(str(url or "").strip())
        host = parts.hostname or ""
    except ValueError:
        return ""
    return host.lower() if parts.scheme in ("http", "https") else ""


def _host_matches(patterns, host):
    if not host:
        return False
    for pattern in patterns:
        base = pattern[2:] if pattern.startswith("*.") else pattern
        if base == "*" or host == base or host.endswith("." + base):
            return True
    return False


def browser_enabled(policy):
    """False when the top-level deny list switches the browser tools off."""
    return not any(entry.lower() == BROWSER_TARGET for entry in policy["deny"])


def require_browser(policy):
    """Raise Denied when the top-level deny list switches the browser tools off."""
    if not browser_enabled(policy):
        raise Denied("The browser is on the local deny list (%s)." % config.policy_path())


def browser_allowed(policy, level, host, approvals=None):
    """True (allowed), False (denied) or None (undecided: ask, or refuse), no prompt."""
    rules = policy["browser"]
    if "*" in rules["deny"] or _host_matches(rules["deny"], host):
        return False
    granted = rules["write"] + (rules["read"] if level == "read" else [])
    approvals = config.load_approvals() if approvals is None else approvals
    levels = ("write",) if level == "write" else ("write", "read")
    remembered = any(_remembered(policy, _approval_key(name, host), approvals) for name in levels)
    if _host_matches(granted, host) or (host and remembered) or policy["mode"] == "open":
        return True
    return None


def authorize_browser(policy, level, url, elicitation=None):
    """Check one `level` ("read" or "write") operation on the page at `url`; return its host."""
    _refuse_while_prompting()
    require_browser(policy)
    host = url_host(url)
    verdict = browser_allowed(policy, level, host)
    if verdict:
        return host
    if verdict is False:
        raise Denied("%s is on the browser deny list (%s)." % (host, config.policy_path()))
    if policy["mode"] == "ask" and host:
        what = "%s %s" % (BROWSER_VERBS[level], host)
        _ask(policy, elicitation, {"kind": level, "host": host}, what, _approval_key(level, host))
        return host
    raise Denied(_browser_refusal(level, host))


def readable_tabs(policy, tabs):
    """(tabs whose page may be read without asking, how many others were left out)."""
    if not browser_enabled(policy):
        return [], len(tabs)
    approvals = config.load_approvals()
    shown = [tab for tab in tabs
             if browser_allowed(policy, "read", url_host(tab.get("url")), approvals)]
    return shown, len(tabs) - len(shown)


def _approval_key(level, host):
    return "browser:%s:%s" % (level, host)


def _browser_refusal(level, host):
    path = config.policy_path()
    if not host:
        return ("Browser access to this tab is not allowed: it is not an http(s) page, "
                "so only \"mode\": \"open\" in %s permits it." % path)
    return ("Browser access is not allowed: %s is not on the browser %s list.\n"
            "  Add %r to \"browser\" -> \"%s\" in %s, or switch \"mode\" to \"ask\" to be "
            "asked each time." % (host, level, host, level, path))


def screenshot_mode(policy, target):
    if _matches(policy.get("screen_deny") or [], target, target["bundle_id"]):
        return "off"
    return policy.get("screenshots", "image")
'''

_SOURCES['lib/browser.py'] = r'''"""Chromium browser access through OpenAI's Chrome plugin extension host.

The Computer Use socket has no browser surface at all, and the plugin's own
`browser-service` refuses to hand its backend to an independently spawned runtime
(see AGENTS.md §4 for the measurements). What does work is talking to the
**extension host** — the native messaging process Chrome/Brave spawns when the
plugin's extension connects — which speaks 4-byte little-endian length-prefixed
JSON-RPC 2.0 on a unix socket in `/tmp/codex-browser-use/`.

    our node_repl kernel --(unix socket, framed JSON-RPC)--> extension host
        --(native messaging)--> the browser extension --> your tab

Methods used: `getInfo`, `getUserTabs`, `claimUserTab`, `attach`/`detach`,
`executeCdp` (page text, navigation and clicks all go through CDP) and `turnEnded`,
the only call that releases a claim. Every request carries the session envelope the
host expects (`session_id`, `turn_id`, `session_context`). Nothing is installed.
Which sites may be read or driven is decided by the caller (lib/policy.py).

The host is spawned on demand by the browser and respawned while the extension's
service worker is suspended, so connection errors are retried (see `_flapping`).
"""

import contextlib
import glob
import json
import os
import re
import subprocess
import time
import uuid

from .repl import NodeRepl

# Extension hosts and plugin browser services rendezvous here (see AGENTS.md §4).
HOST_SOCKET_DIR = "/tmp/codex-browser-use"
REGISTRY = os.path.join(os.path.expanduser("~"), "Library", "Application Support",
                        "OpenAI", "Codex", "chrome-native-hosts-v2.json")
PLUGIN_GLOB = os.path.join(os.path.expanduser("~"), ".codex", "plugins", "cache",
                           "*", "chrome", "*", "scripts", "browser-client.mjs")
PLUGIN_HINT = ("the Chrome browser plugin is not installed. Open the desktop app's "
               "Chrome plugin settings once; it writes %s" % REGISTRY)
HOST_HINT = ("no Chrome extension host is running. Start Chrome (or another supported "
             "Chromium browser) with the Codex/ChatGPT extension installed and open its "
             "side panel, then retry.")
# The native messaging host binary Chrome spawns, as it shows up in `lsof`.
HOST_PROCESS_MARKERS = ("for Chrome", "extension-host", "codex-chrome-native-host")
# Page text returned by browser_tab_context, in characters.
TEXT_LIMIT = 40000


class BrowserError(RuntimeError):
    """Raised when the browser surface is missing or a host call fails."""


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def _usable(path):
    return bool(path) and os.path.isfile(os.path.expanduser(path))


def _registry_paths():
    """Best entry from the descriptor the desktop app maintains (newest first)."""
    data = _read_json(REGISTRY)
    if not isinstance(data, dict):
        return None
    entries = [e for e in (data.get("entries") or []) if isinstance(e, dict)]
    entries.sort(key=lambda e: str(e.get("updatedAt") or ""), reverse=True)
    for entry in entries:
        paths = entry.get("paths") or {}
        if _usable(paths.get("browserClientPath")) and _usable(paths.get("browserServicePath")):
            return {"source": REGISTRY}
    return None


def _cache_paths():
    for client in sorted(glob.glob(PLUGIN_GLOB)):
        if _usable(os.path.join(os.path.dirname(client), "browser-service.mjs")):
            return {"source": os.path.dirname(os.path.dirname(client))}
    return None


def plugin_paths():
    """Where the Chrome plugin lives, or None when it is not installed."""
    return _registry_paths() or _cache_paths()


def _socket_holders(directory):
    """{socket path: command name} for the unix sockets bound under `directory`.

    Tells the extension host apart from the plugin's browser-service sockets that live
    in the same directory (and belong to other runtimes, which we must not poke).
    `lsof -- <path>` does not match unix sockets by path on current macOS, so all of
    them are listed once (`-U`) and ours picked by name. `ps` is useless inside a
    sandbox, `lsof` is not.
    """
    try:
        out = subprocess.run(["lsof", "-nP", "-U", "-Fcn"], capture_output=True,
                             text=True, timeout=5).stdout
    except Exception:
        return {}
    holders, command, prefix = {}, None, directory.rstrip("/") + "/"
    for line in out.splitlines():
        if line.startswith("c"):
            command = line[1:].strip()
        elif line.startswith("n") and line[1:].startswith(prefix):
            holders[line[1:].strip()] = command
    return holders


def host_sockets(directory=HOST_SOCKET_DIR):
    """Sockets an extension host holds right now, newest first.

    Files left behind by earlier hosts have no holder, so they drop out. There is
    deliberately no connect probe: a host serves a single connection and exits as
    soon as that connection closes, so probing would kill the host we want.
    """
    try:
        names = [n for n in os.listdir(directory) if n.endswith(".sock")]
    except OSError:
        return []
    holders = _socket_holders(directory)
    found = [p for p in (os.path.join(directory, n) for n in names)
             if _is_host(holders.get(p))]
    return sorted(found, key=_mtime, reverse=True)


def _is_host(holder):
    return bool(holder) and any(m.lower() in holder.lower() for m in HOST_PROCESS_MARKERS)


def _mtime(path):
    try:
        return os.stat(path).st_mtime
    except OSError:
        return 0.0


def _flapping(message):
    """True for errors that mean "the host moved", not "the request was wrong"."""
    text = str(message or "").lower()
    return any(hint in text for hint in (
        "not connected to an extension host",
        "no chrome extension host is running",
        "timed out waiting for",
        "closed the connection",
        "closed before response",
    ))


def _tab_id(value):
    """Tab ids are integers to the extension's chrome.tabs API, strings in JSON args."""
    text = str(value).strip()
    if text.lstrip("-").isdigit():
        return int(text)
    return text


def _json_reply(text):
    """The JSON value the kernel wrote.

    node_repl can put notes (e.g. "Warning: … was declared with const") on lines
    before the value, so decode from the first line that starts a JSON document.
    """
    if not isinstance(text, str):
        return None
    decoder = json.JSONDecoder()
    for match in re.finditer(r"^[ \t]*[\[{]", text, re.M):
        try:
            return decoder.raw_decode(text, match.end() - 1)[0]
        except ValueError:
            continue
    return None


class HostClient(object):
    """Browser client that speaks to the extension host through node_repl.

    The host validates its peer's code signature, so a plain Python socket is accepted
    and then dropped; `node_repl` (OpenAI-signed, the same hop the Computer Use socket
    needs) is accepted. HELPERS is installed once per kernel: it keeps one connection,
    frames each request as 4-byte little-endian length + JSON, and adds the session
    envelope the plugin itself sends.
    """

    HELPERS = """
globalThis.__cuaNet = globalThis.__cuaNet || await import("node:net");
if (!globalThis.__cuaHost) {
  const state = {sock: null, buf: Buffer.alloc(0), nextId: 0, waiters: new Map(), path: null,
                 session: {session_id: "cua-bootstrap", turn_id: "cua-bootstrap",
                           session_context: "live"}};
  const frame = obj => {
    const body = Buffer.from(JSON.stringify(obj), "utf8");
    const out = Buffer.alloc(4 + body.length);
    out.writeUInt32LE(body.length, 0);
    body.copy(out, 4);
    return out;
  };
  const listen = sock => {
    sock.on("data", chunk => {
      state.buf = Buffer.concat([state.buf, chunk]);
      while (state.buf.length >= 4) {
        const size = state.buf.readUInt32LE(0);
        if (state.buf.length < 4 + size) return;
        let message = null;
        try { message = JSON.parse(state.buf.slice(4, 4 + size).toString("utf8")); } catch (e) {}
        state.buf = state.buf.slice(4 + size);
        if (message && state.waiters.has(message.id)) {
          const settle = state.waiters.get(message.id);
          state.waiters.delete(message.id);
          settle(message);
        }
      }
    });
    sock.on("close", () => { state.sock = null; });
    sock.on("error", () => { state.sock = null; });
  };
  globalThis.__cuaHost = state;
  globalThis.__cuaHostOpen = async candidates => {
    // Only the sockets Python vetted as extension hosts (newest first): the same
    // directory also holds other runtimes' browser-service sockets.
    for (const path of candidates || []) {
      const sock = globalThis.__cuaNet.connect(path);
      const opened = await new Promise(resolve => {
        sock.once("connect", () => resolve(true));
        sock.once("error", () => resolve(false));
        setTimeout(() => resolve(false), 900);
      });
      if (!opened) { try { sock.destroy(); } catch (e) {} continue; }
      state.buf = Buffer.alloc(0);
      state.sock = sock;
      state.path = path;
      listen(sock);
      const probe = await globalThis.__cuaHostCall("getInfo", {}, 5000, true).catch(() => null);
      if (probe && probe.result && probe.result.type) return {path: path, info: probe.result};
      try { sock.destroy(); } catch (e) {}
      state.sock = null;
    }
    return null;
  };
  globalThis.__cuaHostCall = (method, params, timeoutMs, raw) => new Promise(resolve => {
    if (!state.sock) { resolve({error: {message: "not connected to an extension host"}}); return; }
    const id = ++state.nextId;
    state.waiters.set(id, message => {
      if (raw) { resolve(message); return; }
      if (message.error) { resolve({error: message.error}); return; }
      resolve({result: message.result});
    });
    // Explicit ids in params (turnEnded) win over the active session envelope.
    state.sock.write(frame({jsonrpc: "2.0", id: id, method: method,
                            params: Object.assign({}, state.session, params || {})}));
    setTimeout(() => {
      if (state.waiters.has(id)) {
        state.waiters.delete(id);
        resolve({error: {message: "timed out waiting for " + method}});
      }
    }, timeoutMs || 20000);
  });
}
nodeRepl.write("helpers-ready");
"""

    def __init__(self, log=None, timeout=120.0):
        self._log = log or (lambda *_: None)
        self._timeout = timeout
        self._repl = None
        self._ready = False
        self._session = None
        self._held = None
        self._info = None

    # -- kernel ------------------------------------------------------------

    def _kernel(self):
        """The node_repl kernel, with HELPERS installed; respawned when it died."""
        if self._repl is not None and self._repl.alive():
            return self._repl
        repl = NodeRepl(log=self._log).start()
        if "helpers-ready" not in repl.eval(self.HELPERS, timeout=60.0, title="browser helpers"):
            repl.close()
            raise BrowserError("could not install the browser helpers in node_repl")
        self._repl, self._ready, self._info = repl, False, None
        return repl

    def close(self):
        # Never leave a claimed tab behind: the extension only releases on turn end.
        try:
            if self._held:
                self.release()
        except Exception as exc:
            self._log("could not release held tabs on close: %s" % exc)
        if self._repl is not None:
            self._repl.close()
            self._repl = None
        self._ready = False
        self._info = None

    def _eval(self, body, timeout=None):
        text = self._kernel().eval(body, timeout=timeout or self._timeout, title="browser host")
        return _json_reply(text)

    def _ensure(self):
        """Connect to a live extension host, once per kernel."""
        if self._ready and self._info:
            return self._info
        candidates = host_sockets()
        opened = self._eval("nodeRepl.write(JSON.stringify(await __cuaHostOpen(%s)))"
                            % json.dumps(candidates)) if candidates else None
        if not opened:
            raise BrowserError(HOST_HINT)
        self._ready = True
        self._info = opened.get("info") or {}
        return self._info

    def _call(self, method, params=None, timeout_ms=20000, attempts=5):
        """One host call, retrying while the connection is merely flapping.

        With the extension's side panel closed its service worker gets suspended and the
        native host is respawned repeatedly (a fresh socket every few seconds), so a call
        can land on a host that is already dying. Those errors are transient: discover a
        fresh host and try again. Real errors are raised immediately.
        """
        return self._retry(method, attempts,
                           lambda: self._call_once(method, params, timeout_ms))

    def _retry(self, what, attempts, fn):
        attempts = max(1, attempts)
        for attempt in range(attempts):
            try:
                return fn()
            except BrowserError as exc:
                if attempt + 1 >= attempts or not _flapping(str(exc)):
                    raise
                self._log("extension host flapped on %s, retrying" % what)
                time.sleep(1.0)
        raise BrowserError("extension host call %s failed" % what)

    def _call_once(self, method, params, timeout_ms):
        self._ensure()
        reply = self._eval("nodeRepl.write(JSON.stringify(await __cuaHostCall(%s, %s, %d)))"
                           % (json.dumps(method), json.dumps(params or {}), timeout_ms))
        if not isinstance(reply, dict):
            raise BrowserError("extension host call %s returned %r" % (method, reply))
        if not reply.get("error"):
            return reply.get("result")
        self._ready = False  # the host may have gone away; rediscover on the next call
        self._info = None
        error = reply["error"]
        message = error.get("message") if isinstance(error, dict) else error
        raise BrowserError("%s: %s" % (method, message))

    # -- sessions ----------------------------------------------------------
    #
    # The extension books tab claims per session/turn and only `turnEnded` releases
    # them, so a claim that is never ended locks the user's tab out. Two kinds of
    # session are used here:
    #   * a temporary one per call, ended as soon as the call returns;
    #   * one "held" session, created by browser_claim_tab and ended by
    #     browser_release (or when this client closes).

    @staticmethod
    def _new_ids():
        return {"session_id": "cua-" + str(uuid.uuid4()),
                "turn_id": "cua-" + str(uuid.uuid4())}

    def _activate(self, ids):
        self._kernel().eval("globalThis.__cuaHost.session.session_id = %s;"
                            " globalThis.__cuaHost.session.turn_id = %s;"
                            % (json.dumps(ids["session_id"]), json.dumps(ids["turn_id"])),
                            timeout=30.0, title="browser session")
        self._session = ids

    def _fresh_session(self):
        ids = self._new_ids()
        self._activate(ids)
        return ids

    def held_tabs(self):
        return sorted(self._held["tabs"]) if self._held else []

    def _end_session(self, ids):
        try:
            self._call("turnEnded", {"session_id": ids["session_id"],
                                     "turn_id": ids["turn_id"]}, 20000)
        except BrowserError as exc:
            self._log("turnEnded failed: %s" % exc)

    def _claim(self, tab):
        try:
            self._call("claimUserTab", {"tabId": tab}, 20000)
        except BrowserError as exc:
            message = str(exc)
            if "already part of browser session" not in message:
                raise
            current = (self._session or {}).get("session_id")
            if current and current in message:
                return  # our own retry landed after the claim had already succeeded
            raise BrowserError(
                "%s. The tab is still claimed by an earlier browser session (a leftover "
                "from a crashed or interrupted run); reload the Codex/ChatGPT extension "
                "in the browser, or use another tab." % message)

    def _detach(self, tab):
        try:
            self._call("detach", {"tabId": tab}, 20000)
        except BrowserError as exc:
            self._log("could not detach %s: %s" % (tab, exc))

    @contextlib.contextmanager
    def _attached(self, tab):
        """CDP access to a claimed tab for the duration of the block."""
        try:
            self._call("attach", {"tabId": tab}, 20000)
            yield tab
        finally:
            self._detach(tab)

    def _in_session(self, tab_id, action):
        """(action(tab), held) on a claimed, attached tab.

        A tab held by browser_claim_tab stays claimed afterwards; anything else runs in
        a temporary session that is ended in the `finally`, so nothing leaks.
        """
        tab = _tab_id(tab_id)
        held = bool(self._held and tab in self._held["tabs"])
        temporary = None if held else self._fresh_session()
        if held:
            self._activate(self._held["ids"])
        try:
            if temporary is not None:
                self._claim(tab)
            with self._attached(tab):
                return action(tab), held
        finally:
            if temporary is not None:
                self._end_session(temporary)
                self._session = None

    def _evaluate(self, tab, expression, timeout_ms=40000, attempts=3):
        """Evaluate a JSON.stringify(...) expression in the page; its decoded value, or {}."""
        result = self._call("executeCdp", {
            "target": {"tabId": tab},
            "method": "Runtime.evaluate",
            "commandParams": {"expression": expression, "returnByValue": True},
        }, timeout_ms, attempts=attempts)
        value = ((result or {}).get("result") or {}).get("value")
        try:
            decoded = json.loads(value) if isinstance(value, str) else None
        except ValueError:
            decoded = None
        return decoded if isinstance(decoded, dict) else {}

    # -- operations --------------------------------------------------------

    def info(self):
        """Backend info: type, family, name, capabilities, extension instance."""
        return self._retry("getInfo", 5, self._ensure)

    def tabs(self):
        """The user's open top-level tabs, without claiming them."""
        result = self._call("getUserTabs", {}, 20000)
        return [t for t in result if isinstance(t, dict)] if isinstance(result, list) else []

    def tab_context(self, tab_id, expected_url=None):
        """Title, url and up to TEXT_LIMIT characters of page text for one tab.

        This extension build implements neither `executeTabRead` nor the
        `browser_user_get_tab_context` command, so the page is read the way a browser
        agent does it: claim the tab into a session, attach, evaluate a small expression
        over CDP, then end the turn so the claim is released.
        """
        expression = ("JSON.stringify({title: document.title, url: location.href, "
                      "text: ((document.body && (document.body.innerText "
                      "|| document.body.textContent)) || '').slice(0, %d)})" % (TEXT_LIMIT + 1))

        def action(tab):
            page = self._evaluate(tab, expression)
            if not isinstance(page.get("text"), str):
                raise BrowserError("the tab did not return readable text")
            return page

        page, held = self._in_session(tab_id, action)
        text = page["text"]
        return {"url": page.get("url") or expected_url, "title": page.get("title"),
                "text": text[:TEXT_LIMIT], "truncated": len(text) > TEXT_LIMIT, "held": held}

    def claim_tab(self, tab_id):
        """Claim a tab and keep it for later calls, until release() runs."""
        tab = _tab_id(tab_id)
        if self._held is None:
            self._held = {"ids": self._fresh_session(), "tabs": set()}
        else:
            self._activate(self._held["ids"])
        if tab not in self._held["tabs"]:
            self._claim(tab)
            self._held["tabs"].add(tab)
        with self._attached(tab):
            pass  # proves the tab can be scripted (chrome:// pages cannot)
        return {"id": tab, "held": True, "heldTabs": self.held_tabs()}

    def release(self):
        """End the held session: every tab claimed by browser_claim_tab is released."""
        if not self._held:
            return []
        tabs = sorted(self._held["tabs"])
        ids = self._held["ids"]
        self._activate(ids)
        for tab in tabs:
            self._detach(tab)
        self._end_session(ids)
        self._held = None
        self._session = None
        return tabs

    def navigate(self, tab_id, url, wait_seconds=15.0):
        """Load `url` in a tab and wait for the load event."""
        target = str(url or "").strip()
        if not target:
            raise BrowserError("url is required")

        def action(tab):
            self._call("executeCdp", {"target": {"tabId": tab}, "method": "Page.navigate",
                                      "commandParams": {"url": target}}, 40000)
            page, deadline = {}, time.time() + wait_seconds
            while time.time() < deadline and not (page.get("state") == "complete"
                                                  and page.get("url")):
                time.sleep(0.5)
                page = self._evaluate(tab, "JSON.stringify({state: document.readyState, "
                                           "title: document.title, url: location.href})", 20000)
            return {"id": tab, "url": page.get("url") or target,
                    "title": page.get("title"), "readyState": page.get("state")}

        landed, held = self._in_session(tab_id, action)
        landed["held"] = held
        return landed

    def click(self, tab_id, selector, host=None):
        """Click the first element matching a CSS selector in a tab.

        With `host`, the click only happens while the page is still on that host, so a
        page that moved to another site after the policy check is left alone.
        """
        selector = str(selector or "").strip()
        if not selector:
            raise BrowserError("selector is required")
        expression = ("(() => { const host = %s;"
                      " if (host !== null && location.hostname.toLowerCase() !== host)"
                      " return JSON.stringify({found: false, error: 'the page moved to another"
                      " site before the click'});"
                      " const el = document.querySelector(%s);"
                      " if (!el) return JSON.stringify({found: false});"
                      " el.scrollIntoView({block: 'center'}); el.click();"
                      " return JSON.stringify({found: true, tag: el.tagName,"
                      " text: (el.innerText || el.value || '').slice(0, 120)}); })()"
                      % (json.dumps(host), json.dumps(selector)))

        def action(tab):
            # One attempt only: a lost response must not turn into a second click.
            return dict(self._evaluate(tab, expression, attempts=1), id=tab)

        outcome, held = self._in_session(tab_id, action)
        outcome["held"] = held
        return outcome
'''

_SOURCES['lib/mcp_stdio.py'] = r'''"""Minimal MCP stdio transport (newline-delimited JSON-RPC 2.0).

Implements just enough of the Model Context Protocol to be a well-behaved
server for any host: initialize, tools/list, tools/call, ping, cancellations,
and server-initiated `elicitation/create` requests.

Incoming messages are dispatched on a worker thread so a handler may block on a
server-initiated request without deadlocking the reader.
"""

import json
import queue
import sys
import threading
import traceback

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL = "2025-06-18"


class StdioServer(object):
    def __init__(self, name, version, instructions=None, log=None):
        self.name = name
        self.version = version
        self.instructions = instructions
        self._log = log or (lambda *_: None)
        self._out_lock = threading.Lock()
        self._pending = {}
        self._pending_lock = threading.Lock()
        self._next_id = 0
        self._queue = queue.Queue()
        self._client_capabilities = {}
        self._protocol = DEFAULT_PROTOCOL
        self.handlers = {}

    # -- output ------------------------------------------------------------

    def _write(self, message):
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
        with self._out_lock:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()

    def request(self, method, params, timeout=120.0):
        """Server-initiated request. Returns the result, or raises on error."""
        with self._pending_lock:
            self._next_id += 1
            request_id = "srv-%d" % self._next_id
            event = threading.Event()
            box = {}
            self._pending[request_id] = (event, box)
        self._write({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        if not event.wait(timeout):
            with self._pending_lock:
                self._pending.pop(request_id, None)
            raise TimeoutError("client did not answer %s within %.0fs" % (method, timeout))
        if "error" in box:
            raise RuntimeError("client rejected %s: %s" % (method, json.dumps(box["error"])))
        return box.get("result")

    # -- input -------------------------------------------------------------

    def _read_loop(self):
        stream = sys.stdin.buffer
        for raw in iter(stream.readline, b""):
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                self._log("dropping non-JSON line from client")
                continue
            if not isinstance(message, dict):
                continue

            if "method" not in message and "id" in message:
                with self._pending_lock:
                    slot = self._pending.pop(message["id"], None)
                if slot:
                    event, box = slot
                    box.update(message)
                    event.set()
                continue

            self._queue.put(message)
        # The sentinel queues behind every request already read, so a client
        # that closes stdin right after writing still gets its answers.
        self._queue.put(None)

    def _worker(self):
        while True:
            message = self._queue.get()
            if message is None:
                return
            method = message.get("method")
            if method and not method.startswith("notifications/"):
                self._answer(message, method)

    def _answer(self, message, method):
        is_notification = "id" not in message
        try:
            result = self.dispatch(method, message.get("params") or {})
        except Exception as exc:
            self._log("handler error for %s: %s" % (method, exc))
            if not is_notification:
                self._write({"jsonrpc": "2.0", "id": message["id"],
                             "error": {"code": -32603, "message": str(exc),
                                       "data": {"traceback": traceback.format_exc()[-1200:]}}})
            return
        if not is_notification:
            self._write({"jsonrpc": "2.0", "id": message["id"],
                         "result": {} if result is None else result})

    # -- dispatch ----------------------------------------------------------

    def dispatch(self, method, params):
        handler = self.handlers.get(method)
        if handler is not None:
            return handler(params)
        if method == "ping":
            return {}
        if method == "initialize":
            return self._initialize(params)
        if method in ("resources/list", "prompts/list"):
            # Advertised capabilities do not include these; answer empty anyway.
            return {"resources": []} if method.startswith("resources") else {"prompts": []}
        raise ValueError("method not found: %s" % method)

    def _initialize(self, params):
        requested = params.get("protocolVersion")
        self._protocol = requested if requested in PROTOCOL_VERSIONS else DEFAULT_PROTOCOL
        self._client_capabilities = params.get("capabilities") or {}
        return {
            "protocolVersion": self._protocol,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": self.name, "version": self.version},
            "instructions": self.instructions,
        }

    def supports_elicitation(self):
        return bool((self._client_capabilities or {}).get("elicitation"))

    def run(self):
        reader = threading.Thread(target=self._read_loop, daemon=True)
        reader.start()
        worker = threading.Thread(target=self._worker, daemon=True)
        worker.start()
        reader.join()
        worker.join(timeout=5)
        return 0
'''

_SOURCES['lib/daemon.py'] = r'''"""A resident process for the CLI, so that consecutive `--call`s share one bridge.

The Computer Use service exits when its last client disconnects, and launchd keeps a
second between two starts of it. A CLI call that brings its own bridge therefore pays
for a service start every time: 0.6 s, or 1.6 s back to back. `--call` instead hands
its request to a daemon that keeps the bridge open, starting one when none listens.
The daemon is this same program run with `--daemon`; the policy, the approval dialog
and the audit log run inside it exactly as they do in a one-shot call.

What keeps it from being a way around anything:

- Its socket sits in the state directory with mode 0600, and both ends check through
  LOCAL_PEERCRED that the peer is the same user.
- It only serves a caller whose settings are its own: every variable that changes what
  a call does (state directory, policy file, runtime, app-server backend) goes into a
  digest that must match. Otherwise the caller runs the tool itself.
- It serves one request at a time and turns everyone else away at once. A caller that
  is turned away runs the tool itself, so while the daemon shows an approval dialog
  the approval lock refuses that caller as it refuses any other process.
- Nothing but the bridge outlives a request: the policy file is read again for each
  one, approvals held in memory are dropped, and no browser tab stays claimed. A run
  of calls through the daemon may do what the same calls as separate processes may.
- It leaves after `CUA_DAEMON_IDLE` seconds without a request (600; 0 turns the daemon
  off), and when the program on disk is no longer the one it was started from.
"""

import fcntl
import hashlib
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time

from . import config

SOCKET_NAME = "daemon.sock"
LOCK_NAME = "daemon.lock"
LOG_NAME = "daemon.log"
LOG_MAX_BYTES = 256 * 1024
DEFAULT_IDLE_S = 600
# A request carries at most one pasted text, a reply at most one screenshot path.
MAX_LINE = 64 * 1024 * 1024
START_WAIT_S = 5.0
# Variables that change what a call does. CUA_DAEMON_IDLE only says how long a daemon
# lingers, so a caller with another value is still served.
SETTINGS_PREFIXES = ("CUA_", "CODEX_", "SKY_CUA_", "NODE_REPL_")


class Lost(RuntimeError):
    """The daemon accepted a request and went away before answering it."""


def idle_seconds():
    """How long a daemon waits for the next request; 0 means no daemon at all."""
    raw = (os.environ.get("CUA_DAEMON_IDLE") or "").strip()
    try:
        return max(int(float(raw)), 0) if raw else DEFAULT_IDLE_S
    except ValueError:
        return DEFAULT_IDLE_S


def socket_path():
    return os.path.join(config.state_dir(), SOCKET_NAME)


def program():
    """argv that runs this program: the single-file build, or server.py in a checkout."""
    if config.SELF_PATH:
        return [sys.executable or "python3", config.SELF_PATH]
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return [sys.executable or "python3", os.path.join(root, "server.py")]


def build():
    """Changes whenever the program on disk does: path, size and mtime of its files."""
    main = program()[1]
    files = [main]
    if not config.SELF_PATH:
        lib = os.path.dirname(os.path.abspath(__file__))
        files += sorted(os.path.join(lib, name) for name in os.listdir(lib)
                        if name.endswith((".py", ".js")))
    parts = []
    for path in files:
        try:
            info = os.stat(path)
            parts.append("%s:%d:%d" % (path, info.st_size, info.st_mtime_ns))
        except OSError:
            parts.append(path)
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def settings():
    """A digest of the environment a call depends on. Never the values themselves."""
    relevant = sorted((key, value) for key, value in os.environ.items()
                      if key.startswith(SETTINGS_PREFIXES) and key != "CUA_DAEMON_IDLE")
    return hashlib.sha256(json.dumps(relevant).encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------
# wire: one JSON object per line
# --------------------------------------------------------------------------

def _same_user(conn):
    """True when the process on the other end of a unix socket runs as this user."""
    try:
        # SOL_LOCAL, LOCAL_PEERCRED -> struct xucred {u_int version; uid_t uid; short
        # ngroups; gid_t groups[16];}
        version, uid = struct.unpack_from("II", conn.getsockopt(0, 1, 76))
    except (OSError, struct.error):
        return False
    return version == 0 and uid == os.getuid()


def _send(conn, message):
    try:
        conn.sendall(json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n")
        return True
    except OSError:
        return False


def _receive(reader):
    """The next message, or None when the peer is gone or sent something else."""
    try:
        line = reader.readline(MAX_LINE + 1)
    except OSError:
        return None
    if not line.endswith(b"\n"):
        return None
    try:
        message = json.loads(line.decode("utf-8"))
    except ValueError:
        return None
    return message if isinstance(message, dict) else None


# --------------------------------------------------------------------------
# client side
# --------------------------------------------------------------------------

def _connect():
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        conn.connect(socket_path())
    except OSError:
        conn.close()
        return None
    # The state directory can fall back to a shared temporary directory, where the
    # socket could be somebody else's.
    if not _same_user(conn):
        conn.close()
        return None
    return conn


def _start():
    """Start a daemon and connect to it; None when it does not come up."""
    try:
        log_path = os.path.join(config.state_dir(), LOG_NAME)
        config.roll_over(log_path, LOG_MAX_BYTES)
        with open(log_path, "ab") as log:
            child = subprocess.Popen(program() + ["--daemon"], stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=log, cwd="/",
                                     start_new_session=True)
    except OSError:
        return None
    deadline = time.monotonic() + START_WAIT_S
    while time.monotonic() < deadline:
        conn = _connect()
        if conn is not None:
            return conn
        if child.poll() is not None:
            # It left: either another daemon won the race and is the one to talk to,
            # or it cannot run here (no socket allowed, say) and nobody is listening.
            return _connect()
        time.sleep(0.02)
    return None


def _ask(message, timeout=5.0):
    """Send one message to a running daemon and return its first answer, if any."""
    conn = _connect()
    if conn is None:
        return None
    with conn:
        conn.settimeout(timeout)
        if not _send(conn, message):
            return None
        return _receive(conn.makefile("rb"))


def call(request):
    """Have the daemon serve `request`; None means the caller must do the work itself.

    None covers every case in which nothing has run: the daemon is turned off, cannot
    be reached or started, is busy, or runs under other settings. Once the daemon has
    accepted the request its answer is awaited, however long an approval takes. If it
    dies first, Lost is raised: the tool may have run and must not be run again blindly.
    """
    if not idle_seconds():
        return None
    request = dict(request, settings=settings(), build=build())
    for attempt in (0, 1):
        conn = _connect() or _start()
        if conn is None:
            return None
        with conn:
            reader = conn.makefile("rb")
            first = _receive(reader) if _send(conn, request) else None
            if first is None:
                return None
            if first.get("accepted"):
                reply = _receive(reader)
                if reply is None:
                    raise Lost("the daemon stopped before answering; the action may or may "
                               "not have run. Check with get_app_state before repeating it.")
                return reply
            if first.get("refused") != "stale" or attempt:
                return None
        _wait_until_gone()  # an older build is on its way out; start this one
    return None


def _wait_until_gone(timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        conn = _connect()
        if conn is None:
            return
        conn.close()
        time.sleep(0.05)


def ping():
    """{"pid", "idle"} of the daemon serving this state directory, or None."""
    reply = _ask({"ping": True})
    return reply if reply and "pid" in reply else None


def stop():
    """Ask the daemon to leave. True when one was running and has gone."""
    if not _ask({"stop": True}):
        return False
    _wait_until_gone()
    return True


# --------------------------------------------------------------------------
# daemon side
# --------------------------------------------------------------------------

def _listen():
    path = socket_path()
    try:
        os.unlink(path)
    except OSError:
        pass
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    previous = os.umask(0o177)  # the socket is 0600 from the moment it exists
    try:
        listener.bind(path)
    finally:
        os.umask(previous)
    listener.listen(8)
    listener.settimeout(1.0)
    return listener


class Daemon(object):
    """Accepts connections, serves one request at a time, leaves when idle."""

    def __init__(self, handle, log):
        self.handle = handle          # request -> reply, run for one caller at a time
        self.log = log
        self.idle = idle_seconds()
        self.build = build()
        self.settings = settings()
        self.busy = threading.Lock()
        self.leaving = threading.Event()
        self.last_request = time.monotonic()

    def run(self):
        """Serve until idle or told to leave. Returns a process exit code."""
        if not self.idle:
            self.log("the daemon is turned off (CUA_DAEMON_IDLE=0)")
            return 1
        lock = open(os.path.join(config.state_dir(), LOCK_NAME), "a")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return 0  # another daemon already serves this state directory
        try:
            listener = _listen()
        except OSError as exc:
            self.log("the daemon cannot listen on %s: %s" % (socket_path(), exc))
            return 1
        self.log("daemon listening (pid %d, leaves after %ds idle)" % (os.getpid(), self.idle))
        try:
            while not self._should_leave():
                try:
                    conn, _ = listener.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                threading.Thread(target=self._greet, args=(conn,), daemon=True).start()
        finally:
            listener.close()
            try:
                os.unlink(socket_path())
            except OSError:
                pass
            # Let the request in flight finish its answer, but not hold the exit hostage.
            if self.busy.acquire(timeout=5):
                self.busy.release()
        self.log("daemon leaving")
        return 0

    def _should_leave(self):
        if self.leaving.is_set():
            return True
        idle_for = time.monotonic() - self.last_request
        return not self.busy.locked() and idle_for > self.idle

    def _greet(self, conn):
        """Decide what one connection gets: an answer at once, or a turn at the tools."""
        accepted = False
        try:
            if not _same_user(conn):
                return
            conn.settimeout(10)
            reader = conn.makefile("rb")
            request = _receive(reader)
            if request is None:
                return
            if request.get("ping"):
                _send(conn, {"pid": os.getpid(), "idle": self.idle})
            elif request.get("stop"):
                _send(conn, {"stopping": True})
                self.leaving.set()
            elif request.get("build") != self.build or build() != self.build:
                _send(conn, {"refused": "stale"})
                self.leaving.set()
            elif request.get("settings") != self.settings:
                _send(conn, {"refused": "settings"})
            elif not self.busy.acquire(blocking=False):
                _send(conn, {"refused": "busy"})
            else:
                accepted = True
                self._serve(conn, request)
        finally:
            if not accepted:
                conn.close()

    def _serve(self, conn, request):
        try:
            conn.settimeout(None)
            _send(conn, {"accepted": True})
            try:
                reply = self.handle(request)
            except Exception as exc:
                self.log("daemon request failed: %s" % exc.__class__.__name__)
                reply = {"failed": "Computer Use failed: %s" % exc}
            _send(conn, reply)
        finally:
            self.last_request = time.monotonic()
            self.busy.release()
            conn.close()
'''

_SOURCES['lib/appserver_shim.py'] = r'''#!/usr/bin/env python3
"""Minimal stand-in for `codex app-server --listen stdio://`.

Why this exists
---------------
`SkyComputerUseService` spawns `<codex> app-server --listen stdio://` and speaks
line-delimited JSON-RPC to it. With no resolvable `codex` the child dies and
every request fails with `-10005 codex app-server exited before returning a
response`. The real binary is ~314 MB and only ever gets asked six things, so a
small shim can replace it and the whole Codex desktop app becomes optional.

Observed surface (captured with a logging proxy in front of the real binary):

    initialize                -> {userAgent, codexHome, platformFamily, platformOs}
    initialized               (notification, no reply)
    getAuthStatus             -> {authMethod, authToken, requiresOpenaiAuth}
    account/read              -> {account, requiresOpenaiAuth, workspaceRouting}
    configRequirements/read   -> {requirements}
    config/read               -> {config, origins}

Credentials policy
------------------
By default this shim **never reads your credentials**. It answers
`getAuthStatus` with an empty token, which is a response the real server also
produces (it returns `authToken: null` whenever the caller does not ask for the
token). Set `CUA_SHIM_AUTH=passthrough` to instead hand the caller the real
token from `$CODEX_HOME/auth.json`; that mode is opt-in, the token is read per
request, and it is never logged, cached, or written anywhere.

Payloads are never logged. `CUA_SHIM_DEBUG=1` logs method names only.
"""

import json
import os
import sys
import time

CLIENT_VERSION = "26.923.1001242"
USER_AGENT = ("codex-computer-use/0.158.0-alpha.2.1 (Mac OS 27.0.0; arm64) "
              "dumb (codex-computer-use; %s)" % CLIENT_VERSION)

DEBUG = os.environ.get("CUA_SHIM_DEBUG") == "1"
AUTH_MODE = (os.environ.get("CUA_SHIM_AUTH") or "unauthenticated").strip().lower()
AUTH_METHOD = os.environ.get("CUA_SHIM_AUTH_METHOD", "none")
CODE_HOME = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")

# Method-name-only evidence that this shim (not the real CLI) served the service.
# Never records params or results. Disable with CUA_SHIM_TRACE=0.
TRACE = os.environ.get("CUA_SHIM_TRACE", "1") != "0"
TRACE_MAX_BYTES = 64 * 1024


def trace_path():
    state = os.environ.get("CUA_MCP_STATE_DIR")
    if not state:
        state = os.path.join(os.path.expanduser("~"), ".config", "codex-computer-use")
    return os.path.join(state, "appserver-shim.log")


def trace(method):
    if not TRACE:
        return
    path = trace_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if os.path.exists(path) and os.path.getsize(path) > TRACE_MAX_BYTES:
            os.replace(path, path + ".1")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("%s pid=%d auth=%s %s\n"
                     % (time.strftime("%Y-%m-%dT%H:%M:%S"), os.getpid(), AUTH_MODE, method))
    except OSError:
        pass


def debug(*parts):
    if DEBUG:
        print("[codex-appserver-shim]", *parts, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------
# auth
# --------------------------------------------------------------------------

def read_real_auth():
    """Read $CODEX_HOME/auth.json. Only ever called in passthrough mode."""
    try:
        with open(os.path.join(CODE_HOME, "auth.json"), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception as exc:
        debug("auth.json unreadable:", type(exc).__name__)
        return None, None
    tokens = data.get("tokens") if isinstance(data, dict) else None
    if isinstance(tokens, dict):
        token = tokens.get("access_token") or tokens.get("id_token")
    else:
        token = data.get("access_token") or data.get("OPENAI_API_KEY")
    method = data.get("auth_method") or ("chatgpt" if tokens else "apiKey")
    return (token if isinstance(token, str) and token else None), method


def auth_status(params):
    token, method = None, AUTH_METHOD
    if AUTH_MODE == "passthrough":
        token, real_method = read_real_auth()
        method = real_method or AUTH_METHOD
    if not (params or {}).get("includeToken"):
        token = None
    return {"authMethod": method, "authToken": token, "requiresOpenaiAuth": True}


# --------------------------------------------------------------------------
# handlers
# --------------------------------------------------------------------------

def handle_initialize(params):
    return {
        "userAgent": USER_AGENT,
        "codexHome": CODE_HOME,
        "platformFamily": "unix",
        "platformOs": "darwin" if sys.platform == "darwin" else sys.platform,
    }


def handle_account_read(params):
    """`account: null` means "no account", which is the honest answer here."""
    if AUTH_MODE == "passthrough":
        token, _ = read_real_auth()
        if token:
            return {
                "account": {"type": "chatgpt", "email": None, "planType": None},
                "requiresOpenaiAuth": True,
                "workspaceRouting": None,
            }
    return {"account": None, "requiresOpenaiAuth": True, "workspaceRouting": None}


def handle_config_requirements(params):
    # `null` means "no managed/organisation requirements", i.e. no restrictions.
    return {"requirements": None}


def handle_config_read(params):
    """Return a config shape built from the user's own config.toml.

    The real endpoint returns a fully populated struct (~150 keys) plus an
    `origins` map. We return only what a caller could plausibly need for policy
    plus the layers we can parse locally, and let optional fields default.
    """
    from . import config as cfg  # local import: keeps the shim importable alone
    data = cfg.read_toml(os.path.join(CODE_HOME, "config.toml"))
    doc = {
        "model": data.get("model"),
        "model_provider": data.get("model_provider"),
        "approval_policy": data.get("approval_policy"),
        "approvals_reviewer": data.get("approvals_reviewer"),
        "sandbox_mode": data.get("sandbox_mode"),
        "model_context_window": data.get("model_context_window"),
        "model_auto_compact_token_limit": data.get("model_auto_compact_token_limit"),
        "model_reasoning_effort": data.get("model_reasoning_effort"),
        "service_tier": data.get("service_tier"),
        "computer_use": data.get("computer_use"),
        "browser_use": data.get("browser_use"),
        "plugins": data.get("plugins") or {},
        "features": data.get("features") or {},
        "mcp_servers": data.get("mcp_servers") or {},
        "projects": data.get("projects") or {},
        "desktop": data.get("desktop") or None,
        "tui": data.get("tui") or None,
    }
    return {"config": doc, "origins": {}}


HANDLERS = {
    "initialize": handle_initialize,
    "getAuthStatus": auth_status,
    "account/read": handle_account_read,
    "configRequirements/read": handle_config_requirements,
    "config/read": handle_config_read,
}


# --------------------------------------------------------------------------
# transport
# --------------------------------------------------------------------------

def emit(payload):
    sys.stdout.write(json.dumps(payload, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def notification(method, params):
    emit({"method": method, "params": params, "emittedAtMs": int(time.time() * 1000)})


def emit_startup_notifications():
    """Mirror the notifications the real app-server pushes unprompted."""
    notification("remoteControl/status/changed", {
        "status": "disabled",
        "serverName": os.uname().nodename,
        "installationId": None,
        "environmentId": None,
    })


def emit_account_notification():
    notification("account/updated", {"authMode": AUTH_METHOD, "planType": None})


def main(argv):
    # The service spawns us exactly like the real CLI.
    if len(argv) < 2 or argv[1] != "app-server":
        print("codex-appserver-shim: only `app-server` is implemented", file=sys.stderr)
        return 2
    debug("started, auth mode:", AUTH_MODE)
    for raw in sys.stdin.buffer:
        line = raw.strip()
        if not line:
            continue
        try:
            message = json.loads(line.decode("utf-8"))
        except ValueError:
            debug("ignoring unparseable line")
            continue
        if isinstance(message, dict):
            serve(message)
    debug("stdin closed, exiting")
    return 0


def serve(message):
    method, request_id = message.get("method"), message.get("id")
    if method == "initialized":
        emit_startup_notifications()
        emit_account_notification()
        return
    if method is None or request_id is None:
        return  # a response, or another notification: nothing to answer
    debug("request:", method)
    trace(method)
    emit(respond(method, request_id, message.get("params")))


def respond(method, request_id, params):
    handler = HANDLERS.get(method)
    if handler is None:
        return {"jsonrpc": "2.0", "id": request_id,
                "error": {"code": -32601, "message": "method not found: %s" % method}}
    try:
        result = handler(params)
    except Exception as exc:
        return {"jsonrpc": "2.0", "id": request_id,
                "error": {"code": -32603, "message": "%s: %s" % (type(exc).__name__, exc)}}
    # The real server emits account/updated just before answering account/read.
    if method == "account/read":
        emit_account_notification()
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


if __name__ == "__main__":
    if __package__ in (None, ""):
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        __package__ = "lib"
    sys.exit(main(sys.argv))
'''

_SOURCES['lib/bridge.js'] = r'''/*
 * Codex Computer Use — native pipe bridge.
 *
 * Installed once into the `node_repl` JavaScript kernel via its `js` tool, then
 * driven per tool call. It owns a single Unix-domain-socket connection to
 * `SkyComputerUseService` and speaks the length-prefixed JSON-RPC dialect of
 * `CodexComputerUseIPC-5`.
 *
 * Why the indirection exists: the service authenticates its peer with
 * LOCAL_PEERTOKEN against a code-signing requirement, so an arbitrary process
 * cannot connect. `node_repl` ships inside the Codex app, is signed by OpenAI
 * (team 2DC432GLL2) and carries the `com.openai.sky.CUAService` application
 * group, so it satisfies that requirement — this bridge runs inside it.
 *
 * `__SOCKET_PATH__` and `__API_VERSION__` are substituted by lib/repl.py
 * before evaluation, so the protocol version has exactly one source of truth.
 *
 * Installs `globalThis.__cua`:
 *   pingJson(timeoutMs)                        -> JSON string
 *   callJson(requestType, requestJson, ms)     -> JSON string
 *   close()
 */
await (async () => {
  const net = await import("node:net");
  const API = "__API_VERSION__";   // substituted from config.API_VERSION by lib/repl.py
  const MAX_FRAME = 8 * 1024 * 1024;
  const SOCKET_PATH = "__SOCKET_PATH__";

  if (globalThis.__cua && typeof globalThis.__cua.close === "function") {
    try { globalThis.__cua.close(); } catch (e) {}
  }

  let sock = null;
  let buf = Buffer.alloc(0);
  let nextId = 1;
  let connecting = null;
  const pending = new Map();

  const encode = (obj) => {
    const body = Buffer.from(JSON.stringify(obj), "utf8");
    if (body.length > MAX_FRAME) throw new Error("cua frame too large: " + body.length);
    const head = Buffer.alloc(4);
    head.writeUInt32LE(body.length, 0);
    return Buffer.concat([head, body]);
  };

  const drop = (err) => {
    sock = null;
    connecting = null;
    buf = Buffer.alloc(0);
    const reason = String((err && err.message) || err);
    for (const slot of pending.values()) slot({ __transportError: reason });
    pending.clear();
  };

  const onData = (chunk) => {
    buf = Buffer.concat([buf, chunk]);
    while (buf.length >= 4) {
      const len = buf.readUInt32LE(0);
      if (len > MAX_FRAME) { drop(new Error("cua frame too large from server")); return; }
      if (buf.length < 4 + len) break;
      let msg;
      try {
        msg = JSON.parse(buf.subarray(4, 4 + len).toString("utf8"));
      } catch (e) {
        drop(new Error("cua malformed frame: " + e.message));
        return;
      }
      buf = buf.subarray(4 + len);
      const slot = pending.get(msg.id);
      if (slot) {
        pending.delete(msg.id);
        slot(msg);
      }
    }
  };

  const connect = () => {
    if (sock && !sock.destroyed) return Promise.resolve(sock);
    if (connecting) return connecting;
    connecting = new Promise((resolve, reject) => {
      const s = net.connect(SOCKET_PATH);
      s.once("connect", () => {
        sock = s;
        buf = Buffer.alloc(0);
        connecting = null;
        s.on("data", onData);
        s.on("error", drop);
        s.on("close", () => drop(new Error("cua socket closed")));
        resolve(s);
      });
      s.once("error", (e) => { connecting = null; reject(e); });
    });
    return connecting;
  };

  const send = (method, params, timeoutMs) => new Promise((resolve) => {
    connect().then((s) => {
      const id = nextId++;
      const timer = setTimeout(() => {
        pending.delete(id);
        resolve({ __transportError: "cua " + method + " timed out after " + timeoutMs + "ms" });
      }, timeoutMs);
      pending.set(id, (msg) => { clearTimeout(timer); resolve(msg); });
      try {
        s.write(encode({ id, jsonrpc: "2.0", method, params }));
      } catch (e) {
        clearTimeout(timer);
        pending.delete(id);
        resolve({ __transportError: "cua write failed: " + String((e && e.message) || e) });
      }
    }, (e) => resolve({ __transportError: "cua connect failed: " + String((e && e.message) || e) }));
  });

  const toJson = (msg, requestType) => {
    if (msg && msg.__transportError) {
      return JSON.stringify({ ok: false, kind: "transport", error: msg.__transportError });
    }
    if (msg && msg.error) {
      return JSON.stringify({
        ok: false,
        kind: "service",
        code: msg.error.code,
        error: msg.error.message || JSON.stringify(msg.error),
        requestType: requestType || null,
      });
    }
    return JSON.stringify({ ok: true, result: msg ? msg.result : null });
  };

  globalThis.__cua = {
    api: API,
    socketPath: SOCKET_PATH,

    pingJson: async (timeoutMs) => toJson(
      await send("ping", { clientApiVersion: API }, Math.max(1000, Number(timeoutMs) || 5000))),

    callJson: async (requestType, requestJson, timeoutMs) => {
      const ms = Math.max(1000, Number(timeoutMs) || 60000);
      let request;
      try {
        request = requestJson ? JSON.parse(requestJson) : {};
      } catch (e) {
        return JSON.stringify({ ok: false, kind: "client", error: "bad requestJson: " + e.message });
      }
      const msg = await send("request", {
        clientApiVersion: API,
        deadlineUnixMilliseconds: Date.now() + ms,
        request,
        requestType,
      }, ms + 5000);
      return toJson(msg, requestType);
    },

    close: () => { if (sock) { try { sock.end(); } catch (e) {} } sock = null; },
  };

  nodeRepl.write("bridge-ready api=" + API + " socket=" + SOCKET_PATH);
})();
'''

_SOURCES['server.py'] = r'''#!/usr/bin/env python3
"""Codex Computer Use as a generic MCP server.

Exposes the Computer Use tool surface of OpenAI's `SkyComputerUseService` to any
MCP host — Claude Code, Cursor, Codex, or anything else that speaks MCP over
stdio — instead of only to the Codex desktop app.

Transport chain:

    MCP host  --stdio MCP-->  this server
                                  |  drives the `js` tool of
                                  v
                              node_repl   (OpenAI-signed, app-group entitled)
                                  |  node:net, length-prefixed JSON-RPC
                                  v
                      computeruse.sock -> SkyComputerUseService -> your Mac

See README.md for the trust model and the reason each hop is unavoidable.
"""

import argparse
import base64
import json
import os
import plistlib
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from lib import browser as browser_mod
from lib import config, daemon, dialog, guard, policy as policy_mod, vendor_fetch
from lib.browser import BrowserError, HostClient
from lib.mcp_stdio import StdioServer
from lib.repl import NodeRepl, ReplError

VERSION = config.VERSION

LIST_APPS = "ComputerUseIPCListAppsRequest"
GET_SKYSHOT = "ComputerUseIPCAppGetSkyshotRequest"
PERFORM_ACTION = "ComputerUseIPCAppPerformActionRequest"
FRONTMOST_WINDOW = "ComputerUseIPCFrontmostWindowRequest"

INSTRUCTIONS = """\
Computer Use drives real macOS apps through the accessibility tree and screenshots.

Workflow:
  1. Call get_app_state(app) before touching an app. It starts a session if needed
     and returns the app's accessibility tree (and a screenshot).
  2. Act with click / type_text / paste / press_key / scroll / drag / set_value /
     select_text / perform_secondary_action, passing the same `app`.
  3. Call get_app_state(app) again before deciding the next step, so element
     indices are re-derived from fresh state instead of being reused stale.

Notes:
  - `app` accepts a display name, a bundle identifier, or a full app path.
  - Prefer element_index-based actions over raw coordinates.
  - get_app_state returns an accessibility diff by default; pass
    disable_diff=true for a full tree.
  - press_key and type_text target the given app, so they cannot fire global
    shortcuts.
  - type_text chooses between key presses and the clipboard by itself and reports
    which it used; a line break inside a value is shown as \\n in the tree.
  - Action tools take observe=true to return the resulting state with the action,
    instead of a separate get_app_state call.
  - An app is driven where it is: it need not be frontmost, and acting on it does
    not bring it forward. Call focus_app first for Electron and browser-based apps
    (in the background their tree and screenshot lag behind what an action did)
    and before a double-click or drag that is meant to select.
  - get_app_state launches an app that is not running, and that brings it forward.
  - Every app is checked against the service's policy and this server's local
    policy before anything is driven. Browser tools are checked per site:
    browser_status shows which sites may be read and which may be driven.
  - In "ask" mode a system dialog asks the user. While it is open every action is
    refused: wait for the user, and never try to answer the dialog yourself.
"""

MOUSE_BUTTONS = {"left": 0, "l": 0, "right": 1, "r": 1, "middle": 2, "m": 2}
DIRECTIONS = {"up": "up", "u": "up", "down": "down", "d": "down",
              "left": "left", "l": "left", "right": "right", "r": "right"}
SELECTIONS = ("text", "cursor_before", "cursor_after")
# The service requires an explicit paste format and rejects anything else.
PASTE_FORMATS = ("text", "md", "html")
# How type_text delivers its text; "auto" picks one of the other two.
TYPE_METHODS = ("auto", "keys", "paste")


def _prop(kind, description=None, **extra):
    """One JSON-schema property."""
    prop = dict({"type": kind}, **extra)
    if description:
        prop["description"] = description
    return prop


def _tool(name, description, properties=None, required=None, read_only=False):
    schema = {"type": "object", "properties": properties or {}}
    if required:
        schema["required"] = required
    schema["additionalProperties"] = False
    return {"name": name, "description": description, "inputSchema": schema,
            "annotations": {"readOnlyHint": read_only, "destructiveHint": False,
                            "idempotentHint": read_only, "openWorldHint": False}}


def _app_tool(name, description, properties, required=(), read_only=False):
    """A tool scoped to one app: `app` always comes first and is always required."""
    properties = dict({"app": _prop("string", "App name or bundle identifier")}, **properties)
    return _tool(name, description, properties, ["app"] + list(required), read_only)


def _action_tool(name, description, properties, required=()):
    """An app tool that acts on the UI: it also takes `observe`."""
    observe = _prop("boolean", "Also return the app's state after the action (an "
                               "accessibility diff, as get_app_state gives), which saves "
                               "calling get_app_state to look at the result")
    return _app_tool(name, description, dict(properties, observe=observe), required)


TOOLS = [
    _tool("list_apps",
          "List apps on this Mac: currently running apps plus those used in "
          "the last 14 days, with usage counts.", read_only=True),
    _app_tool("get_app_state",
              "Start an app use session if needed, then return the app's key window "
              "state: accessibility tree plus a screenshot. Must be called once per "
              "assistant turn before interacting with the app. Works on an app in the "
              "background and leaves it there; an app that is not running is launched, "
              "which brings it to the front.",
              {"app": _prop("string", "App name, full app path, or unambiguous bundle identifier"),
               "disable_diff": _prop("boolean", "Return the full accessibility tree instead of a diff")},
              read_only=True),
    _action_tool("click", "Click an element by index or by pixel coordinates from a screenshot.",
                 {"element_index": _prop("string", "Element index to click"),
                  "x": _prop("number", "X coordinate in screenshot pixels"),
                  "y": _prop("number", "Y coordinate in screenshot pixels"),
                  "click_count": _prop("integer", "Number of clicks. Defaults to 1"),
                  "mouse_button": _prop("string", "Mouse button. Defaults to left",
                                        enum=["left", "right", "middle"])}),
    _action_tool("type_text",
                 "Type literal text into the focused element. Newlines press Return. "
                 "`method` says how: keys sends key presses, which only produce characters "
                 "the current keyboard layout has (no CJK, emoji or accented letters) and "
                 "pass through any active input method; paste goes through the clipboard, "
                 "one paste per line; auto, the default, uses keys where they are reliable "
                 "and paste otherwise. The result names the method that was used.",
                 {"text": _prop("string", "Literal text to type"),
                  "method": _prop("string", "How to deliver the text. Defaults to auto",
                                  enum=list(TYPE_METHODS))},
                 ["text"]),
    _action_tool("paste",
                 "Insert text through the clipboard instead of typing it: much faster and "
                 "more reliable for long or structured content. Requires a focused editable "
                 "element that handles Command-V. `format` decides how the payload is "
                 "interpreted: text is inserted verbatim, html is rendered as rich text, md "
                 "is rendered as Markdown. The service swaps the clipboard for the duration "
                 "of the paste and restores it afterwards.",
                 {"text": _prop("string", "Text, HTML, or Markdown to paste, per format"),
                  "format": _prop("string", "How to interpret text. Defaults to text",
                                  enum=list(PASTE_FORMATS))},
                 ["text"]),
    _action_tool("press_key",
                 "Press a key or key combination on the keyboard, using xdotool syntax. "
                 'Examples: "a", "Return", "Tab", "super+c", "Up", "KP_0".',
                 {"key": _prop("string", "Key or key combination")}, ["key"]),
    _action_tool("scroll", "Scroll an element in a direction by a number of pages.",
                 {"element_index": _prop("string", "Element index to scroll"),
                  "direction": _prop("string", enum=["up", "down", "left", "right"]),
                  "pages": _prop("number", "Pages to scroll. Defaults to 1")},
                 ["element_index", "direction"]),
    _action_tool("drag", "Drag from one point to another using pixel coordinates.",
                 {key: _prop("number") for key in ("from_x", "from_y", "to_x", "to_y")},
                 ["from_x", "from_y", "to_x", "to_y"]),
    _action_tool("set_value", "Set the value of a settable accessibility element.",
                 {"element_index": _prop("string", "Element index"),
                  "value": _prop("string", "Value to assign")},
                 ["element_index", "value"]),
    _action_tool("select_text",
                 "Select text inside a text element, or place the caret before/after it. "
                 "Use prefix/suffix to disambiguate repeated matches.",
                 {"element_index": _prop("string", "Text element index"),
                  "text": _prop("string", "Target text as shown in the tree"),
                  "prefix": _prop("string"), "suffix": _prop("string"),
                  "selection": _prop("string", "Defaults to text", enum=list(SELECTIONS))},
                 ["element_index", "text"]),
    _action_tool("perform_secondary_action",
                 "Invoke a secondary accessibility action exposed by an element, such as "
                 "expanding a disclosure row or showing a menu. The action name must come "
                 "from the accessibility tree; do not guess.",
                 {"element_index": _prop("string", "Element index"),
                  "action": _prop("string", "Secondary accessibility action name")},
                 ["element_index", "action"]),
    _tool("computer_use_status",
          "Report bridge health: service socket, Codex app, node_repl, policy mode.",
          read_only=True),
    _tool("browser_status",
          "Report the Chrome plugin runtime and the extension host the browser tools "
          "talk to (backend type/family/name, capabilities, held tabs), plus the browser "
          "policy: which sites may be read and which may be driven.",
          read_only=True),
    _tool("browser_tabs",
          "List the user's open top-level browser tabs (id, title, url, tab group) "
          "without claiming them. Only tabs on sites the browser policy lets you read "
          "are listed; the others are just counted in `hidden`.",
          read_only=True),
    _tool("browser_tab_context",
          "Read an open tab's title, url and visible page text (up to 40,000 "
          "characters). Needs read access to the tab's site; the tab is claimed only "
          "for the duration of the read.",
          {"tab_id": _prop("string", "Tab id from browser_tabs")},
          ["tab_id"], read_only=True),
    _tool("browser_claim_tab",
          "Claim an open tab and hold it for this server until browser_release runs, so "
          "later calls do not re-claim it. Needs write access to the tab's site. MCP "
          "only: a CLI call exits at once, so use browser_navigate / browser_click there.",
          {"tab_id": _prop("string", "Tab id from browser_tabs")},
          ["tab_id"]),
    _tool("browser_release",
          "Release every tab this server claimed, ending the browser session. Call it "
          "when finished with a tab claimed by browser_claim_tab. Never blocked by policy."),
    _tool("browser_navigate",
          "Load an http(s) URL in an open tab and wait for it to finish loading. Needs "
          "write access to both the tab's current site and the destination. Claims the "
          "tab for the duration of the call unless browser_claim_tab already holds it.",
          {"tab_id": _prop("string", "Tab id from browser_tabs"),
           "url": _prop("string", "Absolute http(s) URL to load")},
          ["tab_id", "url"]),
    _tool("browser_click",
          "Click the first element matching a CSS selector in an open tab, after "
          "scrolling it into view. Needs write access to the tab's site. Claims the tab "
          "for the duration of the call unless browser_claim_tab already holds it.",
          {"tab_id": _prop("string", "Tab id from browser_tabs"),
           "selector": _prop("string", "CSS selector, e.g. '#submit' or 'a.more'")},
          ["tab_id", "selector"]),
    _tool("frontmost_window",
          "Report which app and window is frontmost right now: bundle identifier, app "
          "name and window title. Shows what the user is looking at, and whether an "
          "app that has to be in front (see focus_app) already is.", read_only=True),
    _tool("focus_app",
          "Bring an app to the front (locally, via `open`, then verified against the "
          "service). Not needed before every action: native apps are driven in the "
          "background just as well. Use it for Electron and browser-based apps, whose "
          "tree and screenshot only catch up once they are in front, before a "
          "double-click or drag that is meant to select, and when an action fails with "
          "frontmostApplicationChanged.",
          {"app": _prop("string", "App name, full app path, or unambiguous bundle identifier")},
          ["app"]),
]


class ComputerUseServer(StdioServer):
    def __init__(self, screenshots=None, log=None, one_shot=False):
        super(ComputerUseServer, self).__init__(
            "codex-computer-use", VERSION, instructions=INSTRUCTIONS, log=log)
        self._log = log or (lambda *_: None)
        self.policy = config.load_policy()
        if screenshots:
            self.policy["screenshots"] = screenshots
        # One tool call per process (the CLI): nothing may be held across calls.
        self._one_shot = one_shot
        self.repl = None
        self._browser = None
        self._repl_lock = threading.Lock()
        self.handlers = {
            "tools/list": lambda params: {"tools": TOOLS},
            "tools/call": self.handle_tool_call,
        }

    def refresh_policy(self, screenshots=None):
        """Start over from the policy file, as every one-shot CLI call does.

        Approvals held in memory go with the old policy: what the next call may do is
        what a new process would be allowed (the file, and approvals.json). A broken
        file raises SystemExit, as at startup."""
        policy = config.load_policy()
        if screenshots:
            policy["screenshots"] = screenshots
        self.policy = policy

    # -- infrastructure ----------------------------------------------------

    def bridge(self):
        """Lazily bring up the service and the node_repl bridge.

        `ping` succeeds even when the service cannot start its own app-server, so
        a listening socket is not proof of a working service. We therefore probe
        with a real request and, on `-10005`, restart the service ourselves with
        a `codex` CLI on its PATH. That is what removes the Codex desktop app
        from the requirement list.
        """
        with self._repl_lock:
            if self.repl is not None and self.repl.alive():
                return self.repl
            if self.repl is not None:
                self.repl.close()
                self.repl = None
            ok, detail = guard.ensure_socket(log=self._log)
            if not ok:
                raise RuntimeError(detail)
            self._log(detail)
            self.repl = NodeRepl(log=self._log).start()
            if not self._service_healthy():
                self._heal_service()
            return self.repl

    def _service_healthy(self):
        """True when the service can reach its app-server."""
        try:
            reply = self.repl.request(LIST_APPS, {}, timeout=60.0)
        except Exception as exc:
            self._log("health probe raised: %s" % exc)
            return False
        if reply.get("ok"):
            return True
        self._log("service health probe failed: %s" % reply.get("error"))
        return False

    def _heal_service(self):
        """Restart the service with a codex CLI on PATH and rebuild the bridge."""
        if guard.codex_app_running():
            raise RuntimeError(
                "Computer Use service cannot reach its app-server, and the Codex "
                "desktop app owns the running instance.\n"
                "  Restart Codex, or quit it so this server can manage the service."
            )
        backend = guard.appserver_backend()
        if backend == "codex" and not config.find_codex_cli():
            raise RuntimeError(
                "Computer Use service cannot start its app-server: CUA_APPSERVER=codex "
                "was requested but no real `codex` CLI was found.\n"
                "  Unset CUA_APPSERVER to use the bundled shim instead."
            )
        self._log("restarting Computer Use service (app-server backend: %s)" % backend)
        ok, detail = guard.restart_service(log=self._log)
        if not ok:
            raise RuntimeError("Computer Use service restart failed: %s" % detail)
        self.repl.close()
        self.repl = NodeRepl(log=self._log).start()
        if not self._service_healthy():
            raise RuntimeError(
                "Computer Use service still cannot reach its app-server after a "
                "restart. See %s for the service's own output."
                % os.path.join(config.state_dir(), "service.log")
            )
        self._log("service recovered: %s" % detail)

    def reset_bridge(self):
        with self._repl_lock:
            if self.repl is not None:
                self.repl.close()
            self.repl = None

    def shutdown(self):
        """Leave nothing behind: release held browser tabs, stop the kernels."""
        if self._browser is not None:
            self._browser.close()
            self._browser = None
        self.reset_bridge()

    def call(self, request_type, payload, timeout=120.0):
        """Send a service request, restarting the bridge once on transport loss."""
        for attempt in (0, 1):
            repl = self.bridge()
            reply = repl.request(request_type, payload, timeout=timeout)
            if reply.get("ok"):
                return reply.get("result")
            if reply.get("kind") == "transport" and attempt == 0:
                self._log("transport failure, restarting bridge: %s" % reply.get("error"))
                self.reset_bridge()
                continue
            raise RuntimeError(reply.get("error") or json.dumps(reply))
        raise RuntimeError("unreachable")

    # -- policy ------------------------------------------------------------

    def elicit(self, message, schema):
        """Ask the client; only handed to the policy when it supports elicitation."""
        result = self.request("elicitation/create",
                              {"message": message, "requestedSchema": schema}, timeout=300.0)
        return result if isinstance(result, dict) else None

    def _elicitation(self):
        """The approval prompt, or None when the client cannot show one."""
        return self.elicit if self.supports_elicitation() else None

    def authorised_app(self, app):
        if not isinstance(app, str) or not app.strip():
            raise ValueError("app is required")
        app = app.strip()
        target = policy_mod.resolve_target(self.bridge(), app)
        resolved = policy_mod.authorize(self.policy, target, app, elicitation=self._elicitation())
        config.audit(self.policy, {
            "event": "app_authorised",
            "app": target["bundle_id"],
            "display_name": target["display_name"],
            "risk": target["risk"],
        })
        return resolved, target

    # -- tools -------------------------------------------------------------

    def handle_tool_call(self, params):
        name = params.get("name")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            return self._error("arguments must be an object")
        try:
            if name == "computer_use_status":
                return self._text(json.dumps(self.status(), indent=2))
            handler = getattr(self, "tool_" + name, None)
            if handler is None:
                return self._error("unknown tool: %s" % name)
            return handler(args)
        except (policy_mod.Denied, RuntimeError, ReplError, ValueError) as exc:
            self._audit_denied(name, args, str(exc))
            return self._error(str(exc))
        except Exception as exc:  # pragma: no cover - defensive
            self._log("unexpected failure in %s: %r" % (name, exc))
            self._audit_denied(name, args, repr(exc))
            return self._error("Computer Use failed: %s" % exc)

    def tool_list_apps(self, args):
        result = self.call(LIST_APPS, {}, timeout=90.0)
        apps = []
        for item in result or []:
            apps.append({
                "id": item.get("bundleIdentifier") or item.get("displayName") or "unknown",
                "displayName": item.get("displayName"),
                "appPath": item.get("appPath"),
                "isRunning": item.get("isRunning"),
                "isFrontmost": item.get("isFrontmost"),
                "lastUsedDate": item.get("lastUsedDate"),
                "useCount": item.get("useCount"),
            })
        return self._text(json.dumps(apps, indent=2, ensure_ascii=False))

    def tool_get_app_state(self, args):
        app, target = self.authorised_app(args.get("app"))
        payload = {"app": app}
        if args.get("disable_diff") is not None:
            payload["disableDiff"] = bool(args["disable_diff"])
        result = self.call(GET_SKYSHOT, payload, timeout=180.0)
        return self._render_state(target, result)

    def tool_click(self, args):
        app, target = self.authorised_app(args.get("app"))
        action = {"click": {
            "at": self._at(args),
            "clickCount": int(args.get("click_count") or 1),
            "mouseButton": self._mouse_button(args.get("mouse_button")),
        }}
        return self._action(app, target, action, "click", args)

    def tool_type_text(self, args):
        app, target = self.authorised_app(args.get("app"))
        if "text" not in args:
            raise ValueError("text is required")
        text = str(args["text"])
        method = str(args.get("method") or "auto").lower()
        if method not in TYPE_METHODS:
            raise ValueError("method must be auto, keys, or paste")
        used = _typing_method(text) if method == "auto" else method
        outcome = {"method": used}
        if used == "keys":
            self._perform(app, target, {"type": {"_0": text}})
        else:
            left = self._type_by_paste(app, target, text, fall_back=method == "auto")
            if left:
                self._perform(app, target, {"type": {"_0": left}})
                outcome = {"method": "keys", "fallback_from": "paste"}
        # Return may have submitted the field and emptied it: nothing to look for then.
        return self._acted(app, target, "type_text", {"type": {"_0": text}}, args,
                           outcome, shows=None if "\n" in text else text)

    def _type_by_paste(self, app, target, text, fall_back):
        """Deliver `text` through the clipboard and return what is left for the keys.

        A newline stays a press of Return, as it is when typed, so each line is pasted
        on its own. When the app does not pick a paste up and `fall_back` is set, the
        rest is handed back if keys can produce it; otherwise the failure stands,
        because keys would silently drop every character the keyboard layout lacks.
        """
        lines = text.replace("\r\n", "\n").split("\n")
        for position, line in enumerate(lines):
            if position:
                self._perform(app, target, {"pressKey": {"_0": "Return"}})
            if not line:
                continue
            try:
                self._perform(app, target, {"paste": {"text": line, "format": "text"}})
            except RuntimeError as exc:
                left = "\n".join(lines[position:])
                if not (fall_back and _paste_unread(str(exc)) and left.isascii()):
                    raise
                self._log("paste was not picked up; typing the rest with keys")
                return left
        return ""

    def tool_paste(self, args):
        app, target = self.authorised_app(args.get("app"))
        if "text" not in args:
            raise ValueError("text is required")
        fmt = str(args.get("format") or "text").lower()
        if fmt not in PASTE_FORMATS:
            raise ValueError("format must be text, md, or html")
        action = {"paste": {"text": str(args["text"]), "format": fmt}}
        return self._action(app, target, action, "paste", args,
                            shows=str(args["text"]) if fmt == "text" else None)

    def tool_press_key(self, args):
        app, target = self.authorised_app(args.get("app"))
        key = str(args.get("key") or "")
        if not key.strip():
            raise ValueError("key is required")
        return self._action(app, target, {"pressKey": {"_0": key}}, "press_key", args)

    def tool_scroll(self, args):
        app, target = self.authorised_app(args.get("app"))
        direction = DIRECTIONS.get(str(args.get("direction") or "").lower())
        if not direction:
            raise ValueError("direction must be up, down, left, or right")
        pages = args.get("pages")
        pages = 1.0 if pages is None else float(pages)
        if pages <= 0:
            raise ValueError("pages must be > 0")
        action = {"scroll": {"at": self._at(args), "direction": direction, "pages": pages}}
        return self._action(app, target, action, "scroll", args)

    def tool_drag(self, args):
        app, target = self.authorised_app(args.get("app"))
        for key in ("from_x", "from_y", "to_x", "to_y"):
            if not _is_number(args.get(key)):
                raise ValueError("%s must be a finite number" % key)
        action = {"drag": {"from": [float(args["from_x"]), float(args["from_y"])],
                           "to": [float(args["to_x"]), float(args["to_y"])]}}
        return self._action(app, target, action, "drag", args)

    def tool_set_value(self, args):
        app, target = self.authorised_app(args.get("app"))
        element, value = self._element_id(args), str(args.get("value", ""))
        action = {"setValue": {"elementID": element, "value": value}}
        return self._action(app, target, action, "set_value", args, shows=value, element=element)

    def tool_select_text(self, args):
        app, target = self.authorised_app(args.get("app"))
        selection = str(args.get("selection") or "text")
        if selection not in SELECTIONS:
            raise ValueError("selection must be text, cursor_before, or cursor_after")
        action = {"selectText": {
            "elementID": self._element_id(args),
            "text": str(args.get("text", "")),
            "selection": selection,
        }}
        if args.get("prefix") is not None:
            action["selectText"]["prefix"] = str(args["prefix"])
        if args.get("suffix") is not None:
            action["selectText"]["suffix"] = str(args["suffix"])
        return self._action(app, target, action, "select_text", args)

    def tool_perform_secondary_action(self, args):
        app, target = self.authorised_app(args.get("app"))
        action_name = str(args.get("action") or "")
        if not action_name.strip():
            raise ValueError("action is required")
        return self._action(app, target, {"performSecondaryAction": {
            "action": action_name,
            "elementID": self._element_id(args),
        }}, "perform_secondary_action", args)

    # -- browser -----------------------------------------------------------
    #
    # The service knows nothing about browsers, so only the policy's `browser`
    # section applies, judged per site from the tab's own url: "read" for page text,
    # "write" for claiming, clicking and navigating (see lib/policy.py).

    def browser_client(self):
        if self._browser is None:
            self._browser = HostClient(log=self._log)
        return self._browser

    def _browser_tab(self, tab_id):
        """The user's open tab with this id; its url is what the policy judges."""
        policy_mod.require_browser(self.policy)
        for tab in self.browser_client().tabs():
            if str(tab.get("id")) == str(tab_id).strip():
                return tab
        raise ValueError("no open browser tab has id %s; call browser_tabs for current ids"
                         % tab_id)

    def authorised_tab(self, args, level):
        """(tab, host) for args["tab_id"], once `level` access to its site is allowed."""
        tab = self._browser_tab(_required(args, "tab_id"))
        return tab, self._authorise_page(level, tab.get("url"))

    def _authorise_page(self, level, url):
        return policy_mod.authorize_browser(self.policy, level, url, self._elicitation())

    def tool_browser_status(self, args):
        plugin = browser_mod.plugin_paths()
        enabled = policy_mod.browser_enabled(self.policy)
        info = {
            "plugin": plugin["source"] if plugin else "(not installed)",
            "extensionHosts": [os.path.basename(p) for p in browser_mod.host_sockets()],
            "policy": dict(self.policy["browser"], mode=self.policy["mode"], enabled=enabled),
        }
        if not enabled:
            return self._json(info)
        try:
            info["backend"] = self.browser_client().info()
            info["heldTabs"] = self.browser_client().held_tabs()
        except BrowserError as exc:
            info["backend"] = None
            info["hint"] = str(exc)
        return self._json(info)

    def tool_browser_tabs(self, args):
        policy_mod.require_browser(self.policy)
        shown, hidden = policy_mod.readable_tabs(self.policy, self.browser_client().tabs())
        self._audit_browser("browser_tabs")
        listing = {"tabs": _render_tabs(shown), "hidden": hidden}
        if hidden:
            listing["hint"] = ("%d tab(s) are on sites the browser policy does not let you "
                               "read; the user can add those sites to \"browser\" -> \"read\" "
                               "in %s." % (hidden, config.policy_path()))
        return self._json(listing)

    def tool_browser_tab_context(self, args):
        tab, host = self.authorised_tab(args, "read")
        context = self.browser_client().tab_context(tab["id"], tab.get("url"))
        if policy_mod.url_host(context.get("url")) != host:
            # The page moved on since browser_tabs: its new site must be readable too.
            self._authorise_page("read", context.get("url"))
        self._audit_browser("browser_tab_context", tab, host)
        return self._json(context)

    def tool_browser_claim_tab(self, args):
        if self._one_shot:
            raise ValueError("browser_claim_tab needs a long-running MCP server: a CLI call "
                             "exits right away and has to release the tab again. Use "
                             "browser_navigate / browser_click, which claim and release "
                             "within one call.")
        tab, host = self.authorised_tab(args, "write")
        claimed = self.browser_client().claim_tab(tab["id"])
        claimed.update(url=tab.get("url"), title=tab.get("title"))
        self._audit_browser("browser_claim_tab", tab, host)
        return self._json(claimed)

    def tool_browser_release(self, args):
        """Never gated: a tightened policy must not be able to strand a claimed tab."""
        released = self._browser.release() if self._browser is not None else []
        self._audit_browser("browser_release")
        return self._json({"released": released})

    def tool_browser_navigate(self, args):
        url = str(_required(args, "url")).strip()
        if not policy_mod.url_host(url):
            raise ValueError("url must be an absolute http(s) URL")
        tab = self._browser_tab(_required(args, "tab_id"))
        if policy_mod.url_host(tab.get("url")):  # a blank page has nothing to lose
            self._authorise_page("write", tab.get("url"))
        host = self._authorise_page("write", url)
        landed = self.browser_client().navigate(tab["id"], url)
        if not policy_mod.browser_allowed(self.policy, "read",
                                          policy_mod.url_host(landed.get("url"))):
            landed.pop("title", None)  # redirected to a site we may not read
        self._audit_browser("browser_navigate", tab, host)
        return self._json(landed)

    def tool_browser_click(self, args):
        selector = _required(args, "selector")
        tab, host = self.authorised_tab(args, "write")
        outcome = self.browser_client().click(tab["id"], selector, host)
        self._audit_browser("browser_click", tab, host)
        return self._json(outcome)

    def _audit_browser(self, tool, tab=None, host=None):
        # Tab id and site only: full URLs can carry tokens and query secrets.
        config.audit(self.policy, {"event": "browser_action", "tool": tool,
                                   "tab": (tab or {}).get("id"), "host": host})

    # -- window focus ------------------------------------------------------

    def _frontmost(self, timeout=60.0):
        result = self.call(FRONTMOST_WINDOW, {}, timeout=timeout)
        return result if isinstance(result, dict) else {}

    def tool_frontmost_window(self, args):
        """Window-level API: which window the service would act on right now."""
        result = self._frontmost()
        config.audit(self.policy, {"event": "frontmost_window",
                                   "app": result.get("bundleIdentifier")})
        return self._json({key: result.get(key)
                           for key in ("bundleIdentifier", "name", "windowTitle")})

    def tool_focus_app(self, args):
        """Raise an app's window locally; no service request can do this."""
        _, target = self.authorised_app(args.get("app"))
        bundle, path = target.get("bundle_id") or "", target.get("app_path") or ""
        if not (bundle or path):
            raise RuntimeError("could not focus %s: no bundle identifier or app path"
                               % target["display_name"])
        _open_app(["-b", bundle] if bundle else ["-a", path], target["display_name"])
        frontmost = self._frontmost_bundle(bundle)
        config.audit(self.policy, {"event": "action", "tool": "focus_app", "app": bundle})
        return self._json({"ok": True, "tool": "focus_app", "app": bundle or path,
                           "frontmost": frontmost,
                           "focused": (frontmost == bundle) if bundle else None})

    def _frontmost_bundle(self, bundle, attempts=10):
        """Wait briefly for the app to actually reach the front, per the service."""
        current = None
        for _ in range(max(1, attempts)):
            time.sleep(0.2)
            try:
                current = self._frontmost(timeout=30.0).get("bundleIdentifier")
            except Exception as exc:
                self._log("could not verify focus: %s" % exc)
                return None
            if not bundle or current == bundle:
                break
        return current

    # -- helpers -----------------------------------------------------------

    def _action(self, app, target, action, tool_name, args, **shown):
        self._perform(app, target, action)
        return self._acted(app, target, tool_name, action, args, {}, **shown)

    def _perform(self, app, target, action):
        """Send one action, opening the app's session first if the service wants one."""
        payload = {"app": app, "action": action}
        try:
            self.call(PERFORM_ACTION, payload, timeout=180.0)
        except RuntimeError as exc:
            if not _needs_session(str(exc)):
                raise
            self._log("no active session; opening one for %s" % target["bundle_id"])
            self.call(GET_SKYSHOT, {"app": app}, timeout=180.0)
            self.call(PERFORM_ACTION, payload, timeout=180.0)

    def _acted(self, app, target, tool_name, action, args, outcome, shows=None, element=None):
        """Audit a finished action and answer it, with the new state under `observe`.

        `shows` is text the action should have left in the focused element (or in
        `element`). The state is only read when it is also returned: every read moves
        the baseline of the next diff, so a silent one would hide the action's effect
        from the caller's next get_app_state.
        """
        config.audit(self.policy, dict(outcome, event="action", tool=tool_name,
                                       app=target["bundle_id"],
                                       arguments=_redact(tool_name, action)))
        answer = dict({"ok": True, "tool": tool_name, "app": target["bundle_id"]}, **outcome)
        if not args.get("observe"):
            return self._text(json.dumps(answer))
        try:
            state = self._render_state(target, self.call(GET_SKYSHOT, {"app": app},
                                                         timeout=180.0))["content"]
        except (RuntimeError, ReplError) as exc:
            # The action went through; failing here would invite doing it twice.
            state = [{"type": "text", "text": "[state unavailable: %s]" % exc}]
        else:
            verified = _state_shows(state[0]["text"], shows, element)
            if verified is not None:
                answer["verified"] = verified
        return {"content": [{"type": "text", "text": json.dumps(answer)}] + state}

    @staticmethod
    def _at(args):
        index = args.get("element_index")
        if index is not None and str(index) != "":
            return {"elementID": {"_0": str(index)}}
        if _is_number(args.get("x")) and _is_number(args.get("y")):
            return {"coordinate": {"_0": [float(args["x"]), float(args["y"])]}}
        raise ValueError("element_index, or both x and y, is required")

    @staticmethod
    def _element_id(args):
        index = args.get("element_index")
        if index is None or str(index) == "":
            raise ValueError("element_index is required")
        return str(index)

    @staticmethod
    def _mouse_button(value):
        if value is None:
            return 0
        if isinstance(value, int) and value in (0, 1, 2):
            return value
        button = MOUSE_BUTTONS.get(str(value).lower())
        if button is None:
            raise ValueError("mouse_button must be left, right, middle, l, r, or m")
        return button

    def _render_state(self, target, result):
        if not isinstance(result, dict):
            raise RuntimeError("service returned no app state")
        skyshot = result.get("skyshot")
        if not isinstance(skyshot, dict):
            raise RuntimeError("service returned no skyshot for %s" % target["bundle_id"])
        text = skyshot.get("text")
        if not isinstance(text, str):
            raise RuntimeError("service returned no accessibility text")
        text = _one_line_per_node(text)
        instructions = skyshot.get("appSpecificInstructions")
        if isinstance(instructions, str) and instructions.strip():
            text = ("<app_specific_instructions>\n%s\n</app_specific_instructions>\n%s"
                    % (instructions, text))

        blocks = [{"type": "text", "text": text}]
        mode = policy_mod.screenshot_mode(self.policy, target)
        shot = skyshot.get("screenshot") or {}
        url = shot.get("url") if isinstance(shot, dict) else None
        if mode in ("image", "both") and isinstance(url, str) and url:
            try:
                raw, mime = _read_image(url)
                blocks.append({"type": "image", "data": raw, "mimeType": mime})
            except Exception as exc:
                self._log("screenshot unavailable: %s" % exc)
                blocks.append({"type": "text",
                               "text": "[screenshot unavailable: %s]" % exc})
        elif mode == "text" and isinstance(url, str) and url:
            blocks.append({"type": "text", "text": "[screenshot: %s]" % url})
        return {"content": blocks}

    def _text(self, text):
        return {"content": [{"type": "text", "text": text}]}

    def _json(self, value):
        return self._text(json.dumps(value, indent=2, ensure_ascii=False))

    def _error(self, message):
        return {"content": [{"type": "text", "text": message}], "isError": True}

    def _audit_denied(self, tool, args, reason):
        config.audit(self.policy, {
            "event": "refused",
            "tool": tool,
            "app": (args or {}).get("app"),
            "reason": reason,
        })

    def status(self):
        # Probe first: bringing the service up is the whole point of the status
        # command, so the environment report then shows the post-start truth.
        probe = self._probe_bridge()
        info = _environment_report(self.policy)
        info.update(probe)
        return info

    def _probe_bridge(self):
        try:
            repl = self.bridge()
            return {"bridge": "running", "bridgeState": repl.ping(),
                    "appServerReachable": self._service_healthy()}
        except Exception as exc:
            return {"bridge": "unavailable: %s" % exc}


def _environment_report(policy):
    """The static half of computer_use_status: components, backend, policy."""
    vendor = config.vendor_dir()
    info = {
        "version": VERSION,
        "socket": config.socket_path(),
        "socketConnectable": guard.socket_connectable(),
        "servicePids": guard.service_pids(),
        "codexCli": config.find_codex_cli() or "(not found - not needed with the shim)",
        "appServerBackend": guard.appserver_backend(),
        "appServerAuthMode": os.environ.get("CUA_SHIM_AUTH", "unauthenticated"),
        "codexApp": config.codex_app() or "(not found)",
        "codexAppRunning": guard.codex_app_running(),
        "codexAppRequired": False,
        "cuaServiceApp": config.cua_service_app(),
        "vendorDir": vendor or "(none - using installed Codex components)",
        "vendorCandidates": [e["path"] for e in config.vendor_report() if e["usable"]],
        "vendorHome": config.VENDOR_HOME_TREE,
        "launchAgent": guard.agent_plist_path() if guard.agent_installed() else "(not installed)",
        "launchAgentLoaded": guard.agent_loaded(),
        "nodeRepl": config.node_repl_command()[0],
        "cliDaemon": _daemon_report(),
    }
    info.update(_policy_report(policy))
    plugin = browser_mod.plugin_paths()
    info["browserPlugin"] = plugin["source"] if plugin else "(not installed)"
    if not vendor:
        info["vendorHint"] = guard.fetch_vendor_hint()
    return info


def _daemon_report():
    """off | not running | running (pid N): the process that serves `--call`."""
    if not daemon.idle_seconds():
        return "off (CUA_DAEMON_IDLE=0)"
    resident = daemon.ping()
    return "running (pid %s)" % resident["pid"] if resident else "not running"


def _policy_report(policy):
    return {
        "policyMode": policy["mode"],
        "policyPath": config.policy_path(),
        "screenshots": policy["screenshots"],
        "approvalPrompt": policy["approvals"]["prompt"],
        "temporaryApprovalMinutes": policy["approvals"]["temporary_minutes"],
        "approvalPending": dialog.pending(),
    }


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


# The service refuses actions until a state read has opened a session. It words
# this differently depending on the build (-10011 noActiveSession, or a message
# telling the caller to run get_app_state first), so match both.
_SESSION_HINTS = ("noactivesession", "-10011", "is not active for",
                  "must call `get_app_state`", "call get_app_state")


def _needs_session(message):
    lowered = (message or "").lower()
    return any(hint in lowered for hint in _SESSION_HINTS)


def _redact(tool_name, action):
    if tool_name in ("type_text", "paste", "set_value", "select_text"):
        body = json.dumps(action)
        return {"redacted": True, "length": len(body)}
    return action


def _typing_method(text):
    """`keys` or `paste`: what type_text's `auto` uses for this text.

    Key presses only produce what the current keyboard layout has, so the service
    drops CJK, emoji and accented letters under every input source. With an input
    method active (Pinyin, Kana, ...) ASCII punctuation is at risk too, because the
    method gets the keys first. Letters, digits and spaces arrive either way.
    """
    if not text.isascii():
        return "paste"
    plain = all(char.isalnum() or char in " \t\r\n" for char in text)
    return "keys" if plain or _ascii_keyboard() else "paste"


# The last answer of _ascii_keyboard() and when it expires (time.monotonic()).
_KEYBOARD = {"ascii": False, "until": 0.0}


def _ascii_keyboard():
    """True when a plain keyboard layout is selected, not an input method.

    Asked of the system at most every three seconds: the selection changes when the
    user switches it, not between two calls of a tool.
    """
    now = time.monotonic()
    if now >= _KEYBOARD["until"]:
        _KEYBOARD.update(ascii=_read_ascii_keyboard(), until=now + 3.0)
    return _KEYBOARD["ascii"]


def _read_ascii_keyboard():
    """Read the selected input sources from the HIToolbox preferences, which follow
    the input menu at once. Unreadable counts as an input method: that costs a paste,
    the other mistake costs characters."""
    try:
        exported = subprocess.run(["defaults", "export", "com.apple.HIToolbox", "-"],
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  timeout=5).stdout
        sources = plistlib.loads(exported).get("AppleSelectedInputSources") or []
        kinds = [source.get("InputSourceKind") for source in sources
                 if isinstance(source, dict)]
    except Exception:
        return False
    return ("Keyboard Layout" in kinds
            and not any(kind in ("Input Mode", "Keyboard Input Method") for kind in kinds))


def _paste_unread(message):
    """The service's complaint when the target app never took the clipboard."""
    return "read the clipboard" in (message or "").lower()


_FOCUSED = "The focused UI element is "
# What can follow the nodes instead of, or after, the focused element: the selected
# text in a fence, the selected elements, and a note about either.
_SELECTED_TEXT = "Selected text: ```"
_SELECTED_NODES = "Selected:"
_NOTE = "Note: Pay special attention"
# How a node's line starts, in a tree and (after ~ or +) in a diff. A line of a value
# can start the same way: "3 apples".
_NODE_START = re.compile(r"[~+]?\t*\d+ ")


def _ends_nodes(line):
    return line == _SELECTED_NODES or line.startswith((_SELECTED_TEXT, _NOTE))


def _one_line_per_node(text):
    """Show the line breaks inside element values as `\\n`, so every node is one line.

    The service prints a value as it is: the second line of a text area starts at
    column 0 and reads like another node. A line that does not start like a node is
    therefore joined to the node above it. One that does (a value's own "3 apples")
    cannot be told from a node in general and stays where it is, except in the focused
    element: the text repeats that element in full after the nodes, which gives its
    exact extent. Indices are never touched, and what follows the nodes (the selection
    and the note about it) is passed through.
    """
    tree, focused, rest = text, None, ""
    cut = text.rfind("\n" + _FOCUSED)
    if cut >= 0 and _NODE_START.match(text, cut + 1 + len(_FOCUSED)):
        focused = text[cut + 1 + len(_FOCUSED):]
        stops = [at for at in (focused.find("\n" + _SELECTED_TEXT),
                               focused.find("\n" + _SELECTED_NODES + "\n"),
                               focused.find("\n" + _NOTE)) if at >= 0]
        if stops:
            focused, rest = focused[:min(stops)], focused[min(stops):]
        tree = _join_focused(text[:cut], focused)
    lines = tree.split("\n")
    shown, in_node = [], False
    for position, line in enumerate(lines):
        if _ends_nodes(line):
            shown.extend(lines[position:])
            break
        # A blank line right before what follows the nodes separates the two;
        # anywhere else in a node it is the value's own trailing line break.
        separator = line == "" and (position + 1 == len(lines)
                                    or _ends_nodes(lines[position + 1]))
        if _NODE_START.match(line):
            shown.append(line)
            in_node = True
        elif in_node and not separator:
            shown[-1] += "\\n" + line
        else:
            shown.append(line)
            in_node = False
    if focused is not None:
        shown.append(_FOCUSED + focused.replace("\n", "\\n") + rest)
    return "\n".join(shown)


def _join_focused(tree, focused):
    """`tree` with the focused element's lines joined, wherever it stands as a node."""
    if "\n" not in focused:
        return tree
    start = tree.find(focused)
    while start >= 0:
        line_start = tree.rfind("\n", 0, start) + 1
        end = start + len(focused)
        if (re.fullmatch(r"[~+]?\t*", tree[line_start:start])
                and (end == len(tree) or tree[end] == "\n")):
            return tree[:start] + focused.replace("\n", "\\n") + tree[end:]
        start = tree.find(focused, start + 1)
    return tree


def _state_shows(state, shows, element=None):
    """Whether a rendered state has `shows` in the focused element, or in `element`.

    None when there is nothing to look for or the state does not list that element
    (a diff leaves unchanged ones out), so False always means it was looked at.
    """
    if not shows:
        return None
    if element is None:
        own = re.compile(re.escape(_FOCUSED))
    else:  # its line in the tree or diff, or its repeat as the focused element
        own = re.compile(r"(?:%s|[~+]?\t*)%s " % (re.escape(_FOCUSED), re.escape(str(element))))
    lines = [line for line in state.split("\n") if own.match(line)]
    if not lines:
        return None
    needle = shows.replace("\n", "\\n")
    return any(needle in line for line in lines)


def _read_image(url):
    """Fetch a skyshot and return (base64, mimeType).

    The service currently hands back JFIF/JPEG despite the `.png` naming, so the
    media type is sniffed from the payload rather than assumed.
    """
    if url.startswith("file://"):
        with open(_file_path(url), "rb") as fh:
            payload = fh.read()
    elif url.startswith("data:"):
        header, _, encoded = url.partition(",")
        mime = header[5:].split(";", 1)[0] or "image/png"
        return encoded, mime
    else:
        with urllib.request.urlopen(url, timeout=30) as resp:  # noqa: S310 - service-provided URL
            payload = resp.read()
            mime = (resp.headers.get("Content-Type") or "").split(";", 1)[0]
        if mime.startswith("image/"):
            return base64.b64encode(payload).decode("ascii"), mime
    return base64.b64encode(payload).decode("ascii"), _sniff_mime(payload)


def _required(args, key):
    value = args.get(key)
    if value is None or not str(value).strip():
        raise ValueError("%s is required" % key)
    return value


def _open_app(argv, name):
    """`open <argv>`: bring an app to the front, or explain why it did not come."""
    try:
        subprocess.run(["open"] + argv, check=True, capture_output=True, timeout=30)
    except subprocess.TimeoutExpired:
        raise RuntimeError("focusing %s timed out" % name)
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or b"").decode("utf-8", "replace").strip()
        raise RuntimeError("could not focus %s (%s): %s" % (name, argv[-1], detail or exc))


def _render_tabs(tabs):
    """The user's tabs, trimmed to what a caller needs to pick one."""
    rendered = []
    for tab in tabs or []:
        entry = {key: tab[key] for key in ("id", "title", "url", "tabGroup", "lastOpened")
                 if tab.get(key) is not None}
        if entry:
            rendered.append(entry)
    return rendered


def _file_path(url):
    """Local path of a `file://` URL; anything else is returned unchanged."""
    if url.startswith("file://"):
        return urllib.request.url2pathname(urllib.parse.urlparse(url).path)
    return url


def _state_file(kind, name):
    """A fresh, timestamped path under <state>/<kind>/.

    The stamp goes down to the millisecond: calls through the CLI daemon come several
    a second, and a name that only carried the second let one screenshot replace another.
    """
    directory = os.path.join(config.state_dir(), kind)
    os.makedirs(directory, exist_ok=True)
    now = time.time()
    while True:
        stamp = "%s-%03d" % (time.strftime("%Y%m%d-%H%M%S", time.localtime(now)),
                             int(now * 1000) % 1000)
        path = os.path.join(directory, "%s-%s" % (stamp, name))
        if not os.path.exists(path):
            return path
        now += 0.001


def _sniff_mime(payload):
    if payload.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if payload.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if payload.startswith(b"RIFF") and payload[8:12] == b"WEBP":
        return "image/webp"
    if payload.startswith(b"GIF8"):
        return "image/gif"
    return "image/png"


# --------------------------------------------------------------------------
# command line
# --------------------------------------------------------------------------

def _log(*parts):
    print("[codex-computer-use]", *parts, file=sys.stderr, flush=True)


def _cli_call(args):
    """One-shot tool invocation for agents that can only run shell commands.

    The MCP result is printed as JSON. Image blocks are spilled to files and
    replaced by their path, because a base64 screenshot is useless on a TTY and
    wasteful in a transcript.
    """
    tool_args, problem = _cli_arguments(args)
    if problem:
        print("error: %s" % problem, file=sys.stderr)
        return 2
    try:
        reply = daemon.call({"tool": args.call, "arguments": tool_args,
                             "screenshots": args.screenshots})
    except daemon.Lost as exc:
        reply = {"failed": str(exc)}
    if reply is None:  # no daemon for this call: bring up a bridge of our own
        server = ComputerUseServer(screenshots=args.screenshots, log=_log, one_shot=True)
        try:
            payload = _tool_payload(server, args.call, tool_args)
        finally:
            server.shutdown()
    elif "exit" in reply:
        raise SystemExit(reply["exit"])
    else:
        payload = reply.get("payload") or {
            "tool": args.call, "isError": True,
            "content": [{"type": "text", "text": str(reply.get("failed") or "no answer")}]}
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 1 if payload["isError"] else 0


def _tool_payload(server, tool, tool_args):
    """Run one tool and shape its MCP result for the CLI: images become file paths."""
    result = server.handle_tool_call({"name": tool, "arguments": tool_args})
    keep = server.policy["screenshots_keep"]
    content = [_spill_image(block, tool, keep) if block.get("type") == "image" else block
               for block in result.get("content") or []]
    return {"tool": tool, "isError": bool(result.get("isError")), "content": content}


def _cmd_daemon(args):
    """Serve `--call` requests over the state directory's socket until idle.

    Each request is a one-shot CLI call that happens to find the bridge open: the
    policy is read again, nothing approved in memory carries over, and a tab cannot
    be held from one request to the next.
    """
    server = ComputerUseServer(log=_log, one_shot=True)

    def handle(request):
        try:
            server.refresh_policy(request.get("screenshots"))
        except SystemExit as exc:  # a broken policy file ends the call, not the daemon
            return {"exit": str(exc)}
        return {"payload": _tool_payload(server, str(request.get("tool")),
                                         request.get("arguments") or {})}

    resident = daemon.Daemon(handle, _log)
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda _number, _frame: resident.leaving.set())
    try:
        code = resident.run()
    finally:
        server.shutdown()
    # Connection threads may still sit in a read; leave as _terminate() does.
    os._exit(code)


def _cmd_remove_agent(args):
    daemon.stop()  # or it lingers, holding a bridge to a service that is gone
    return _report(guard.uninstall_agent(log=_log))


def _cmd_stop_daemon(args):
    print("daemon stopped" if daemon.stop() else "no daemon is running")
    return 0


def _cli_arguments(args):
    """(tool arguments, None), or (None, what is wrong with the invocation)."""
    raw = args.json
    if raw is None or raw == "-":
        raw = sys.stdin.read() if not sys.stdin.isatty() else ""
    raw = (raw or "").strip()
    try:
        tool_args = json.loads(raw) if raw else {}
    except ValueError as exc:
        return None, "--json is not valid JSON: %s" % exc
    if not isinstance(tool_args, dict):
        return None, "--json must be a JSON object"
    known = {t["name"] for t in TOOLS}
    if args.call not in known:
        return None, "unknown tool %r. Known: %s" % (args.call, ", ".join(sorted(known)))
    return tool_args, None


_IMAGE_EXTENSIONS = {"image/jpeg": ".jpg", "image/png": ".png",
                     "image/webp": ".webp", "image/gif": ".gif"}


def _spill_image(block, tool, keep=0):
    """Write an image block under the state dir; return a block that points at it.

    `keep` is the policy's `screenshots_keep`. Every call adds a file of 100-900 KB,
    so without a cap the directory grows by hundreds of megabytes.
    """
    try:
        path = _state_file("screenshots", tool + _IMAGE_EXTENSIONS.get(block.get("mimeType"),
                                                                       ".img"))
        with open(path, "wb") as fh:
            fh.write(base64.b64decode(block["data"]))
    except Exception as exc:
        return {"type": "text", "text": "[screenshot could not be saved: %s]" % exc}
    if keep:
        _prune_screenshots(os.path.dirname(path), keep)
    return {"type": "image", "path": path, "mimeType": block.get("mimeType")}


# What _state_file() names a spilled screenshot: YYYYMMDD-HHMMSS-mmm-<tool>.<extension>
# (releases before the CLI daemon left the milliseconds out).
_SPILLED_NAME = re.compile(r"\d{8}-\d{6}-.+\.(?:jpg|png|webp|gif|img)$")


def _prune_screenshots(directory, keep):
    """Delete all but the `keep` newest spilled screenshots in `directory`.

    The timestamp leads the name, so name order is age order. Files this module did
    not name are left alone, and one that cannot be removed is skipped.
    """
    try:
        names = sorted(name for name in os.listdir(directory) if _SPILLED_NAME.match(name))
    except OSError:
        return
    for name in names[:max(len(names) - keep, 0)]:
        try:
            os.remove(os.path.join(directory, name))
        except OSError:
            pass


def _report(result):
    ok, detail = result
    print(detail)
    return 0 if ok else 1


def _yes_no(flag):
    return "yes" if flag else "no"


def _cmd_vendor(args):
    resolved = config.vendor_dir()
    print("resolved: %s" % (resolved or "(none - will fall back to installed Codex)"))
    print("")
    row = "%-6s %-8s %-10s %-6s %s"
    print(row % ("use", "service", "node_repl", "node", "path"))
    for entry in config.vendor_report():
        print(row % ("<-" if entry["path"] == resolved else "", _yes_no(entry["service"]),
                     _yes_no(entry["node_repl"]), _yes_no(entry["node"]), entry["path"]))
    if not resolved:
        print("")
        print(guard.fetch_vendor_hint())
    return 0


def _cmd_fetch_vendor(args):
    argv = []
    if args.fetch_vendor == "latest":
        argv.append("--latest")
    elif args.fetch_vendor != "verified":
        argv += ["--version", args.fetch_vendor]
    argv += [flag for flag, on in (("--force", args.force), ("--dry-run", args.dry_run)) if on]
    return vendor_fetch.main(argv, default_dest=config.VENDOR_HOME_TREE)


def _cmd_list_tools(args):
    print(json.dumps({
        "server": {"name": "codex-computer-use", "version": VERSION},
        "tools": [{"name": t["name"], "description": t["description"],
                   "inputSchema": t["inputSchema"]} for t in TOOLS],
    }, indent=2, ensure_ascii=False))
    return 0


def _cmd_preflight(args):
    info = guard.preflight(log=_log)
    for key, value in sorted(info.items()):
        if key != "node_repl_env":
            print("%-14s %s" % (key, value))
    return 0


def _cmd_status(args):
    server = ComputerUseServer(screenshots=args.screenshots, log=_log, one_shot=True)
    try:
        print(json.dumps(server.status(), indent=2))
    finally:
        server.shutdown()
    return 0


# (flag, argparse options), in --help order.
_ARGUMENTS = [
    ("--screenshots", {"choices": ("image", "text", "both", "off"),
                       "help": "override the policy screenshot mode"}),
    ("--preflight", {"action": "store_true", "help": "check prerequisites and exit"}),
    ("--status", {"action": "store_true", "help": "print bridge status and exit"}),
    ("--install-agent", {"action": "store_true",
                         "help": "install/refresh the LaunchAgent that runs the service and exit"}),
    ("--remove-agent", {"action": "store_true",
                        "help": "remove the LaunchAgent from this user and exit"}),
    ("--install-vendor", {"nargs": "?", "const": config.VENDOR_HOME_TREE, "metavar": "DIR",
                          "help": "copy the macOS runtime (service + node_repl + node) into DIR "
                                  "(default ~/.codex-computer-use/vendor/macos) and exit"}),
    ("--fetch-vendor", {"nargs": "?", "const": "verified", "metavar": "VERSION",
                        "help": "download the macOS runtime from OpenAI's distribution feed "
                                "and exit (default: the project-verified build; pass "
                                "'latest', or an explicit version, to override)"}),
    ("--vendor-list", {"action": "store_true",
                       "help": "list the builds OpenAI's distribution feed offers and exit"}),
    ("--dry-run", {"action": "store_true",
                   "help": "with --fetch-vendor: resolve and print the plan without "
                           "downloading anything"}),
    ("--force", {"action": "store_true",
                 "help": "with --install-vendor / --fetch-vendor: replace an existing copy"}),
    ("--vendor", {"action": "store_true", "help": "show every vendor lookup location and exit"}),
    ("--list-tools", {"action": "store_true",
                      "help": "print the tool catalogue as JSON and exit (CLI mode)"}),
    ("--call", {"metavar": "TOOL",
                "help": "invoke one tool and print its MCP result as JSON (CLI mode). "
                        "Arguments come from --json or, if absent, from stdin."}),
    ("--json", {"metavar": "ARGS",
                "help": "JSON object of tool arguments for --call (use '-' to force stdin)"}),
    ("--daemon", {"action": "store_true",
                  "help": "serve --call requests from one resident process until idle; "
                          "--call starts it by itself (CUA_DAEMON_IDLE=0 turns it off)"}),
    ("--stop-daemon", {"action": "store_true", "help": "stop that resident process and exit"}),
]

# One-shot commands, checked in this order; the first flag that is set wins.
_COMMANDS = [
    ("remove_agent", _cmd_remove_agent),
    ("vendor", _cmd_vendor),
    ("vendor_list", lambda args: vendor_fetch.main(["--list"],
                                                    default_dest=config.VENDOR_HOME_TREE)),
    ("fetch_vendor", _cmd_fetch_vendor),
    ("install_vendor", lambda args: _report(
        guard.install_vendor(args.install_vendor, log=_log, force=args.force))),
    ("install_agent", lambda args: _report(guard.install_agent(log=_log))),
    ("list_tools", _cmd_list_tools),
    ("stop_daemon", _cmd_stop_daemon),
    ("daemon", _cmd_daemon),
    ("call", _cli_call),
    ("preflight", _cmd_preflight),
    ("status", _cmd_status),
]


def build_parser():
    parser = argparse.ArgumentParser(prog="codex-computer-use",
                                     description="Codex Computer Use as a generic MCP server")
    for flag, options in _ARGUMENTS:
        parser.add_argument(flag, **options)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    for flag, command in _COMMANDS:
        if getattr(args, flag):
            return command(args)
    server = ComputerUseServer(screenshots=args.screenshots, log=_log)
    _log("starting v%s (policy mode: %s, policy: %s)"
         % (VERSION, server.policy["mode"], config.policy_path()))
    # Hosts stop a server with SIGTERM (Ctrl-C sends SIGINT): clean up, then leave.
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda number, _frame: _terminate(server, number))
    try:
        return server.run()
    finally:
        server.shutdown()


def _terminate(server, signum):
    """Release held tabs and the kernels, then exit without interpreter finalization.

    The stdin reader thread is still blocked in read() holding the buffer's lock, and
    finalizing sys.stdin under it aborts the interpreter ("Fatal Python error:
    _enter_buffered_busy"), which macOS then reports as a crash. A second signal
    during the cleanup kills the process outright.
    """
    signal.signal(signum, signal.SIG_DFL)
    try:
        server.shutdown()
    finally:
        os._exit(128 + signum)


if __name__ == "__main__":
    sys.exit(main())
'''

_SOURCES['lib/__init__.py'] = r'''"""Implementation modules for codex-computer-use."""
'''

_MODULE_ORDER = ['config', 'vendor_fetch', 'guard', 'repl', 'dialog', 'policy', 'browser', 'mcp_stdio', 'daemon', 'appserver_shim']

# ---------------------------------------------------------------------------
# bootstrap
# ---------------------------------------------------------------------------

def _install_lib_package():
    """Register the embedded sources as a real `lib` package in sys.modules.

    This is what lets the sources keep their original absolute and relative
    imports (`from lib import config`, `from . import config`) unchanged.
    """
    if "lib" in sys.modules and getattr(sys.modules["lib"], "__cua_bundled__", False):
        return sys.modules["lib"]

    package = types.ModuleType("lib")
    package.__path__ = []
    package.__cua_bundled__ = True
    sys.modules["lib"] = package

    for name in _MODULE_ORDER:
        key = "lib/%s.py" % name
        module = types.ModuleType("lib." + name)
        module.__package__ = "lib"
        module.__file__ = key
        sys.modules["lib." + name] = module
        setattr(package, name, module)
        exec(compile(_SOURCES[key], key, "exec"), module.__dict__)

    # Pieces that normally come from sibling files on disk.
    sys.modules["lib.repl"].BRIDGE_SOURCE = _SOURCES["lib/bridge.js"]
    sys.modules["lib.config"].SELF_PATH = os.path.realpath(os.path.abspath(sys.argv[0]))
    return package


def _run_server():
    _install_lib_package()
    module = types.ModuleType("__main__")
    module.__file__ = os.path.abspath(sys.argv[0])
    module.__package__ = None
    sys.modules["__main__"] = module
    exec(compile(_SOURCES["server.py"], "codex-computer-use", "exec"), module.__dict__)
    return 0


def _run_shim(argv):
    _install_lib_package()
    return sys.modules["lib.appserver_shim"].main(argv)


def _unpack(destination):
    written = []
    for key, source in sorted(_SOURCES.items()):
        target = os.path.join(destination, key)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as fh:
            fh.write(source)
        written.append(target)
    for target in written:
        print(target)
    print("\n%d files written to %s" % (len(written), destination))
    return 0


def _dispatch():
    argv = sys.argv
    if len(argv) > 1 and argv[1] == "app-server":
        return _run_shim(argv)
    if len(argv) > 1 and argv[1] == "--unpack":
        return _unpack(argv[2] if len(argv) > 2 else os.path.join(os.getcwd(), "unpacked"))
    return _run_server()


if __name__ == "__main__":
    sys.exit(_dispatch())
