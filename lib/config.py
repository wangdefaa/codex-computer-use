"""Path and configuration discovery for the Codex Computer Use bridge.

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
