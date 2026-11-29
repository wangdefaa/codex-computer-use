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

# The script people and hosts run: <skill>/bin/cua.py, two folders above this one.
ENTRY = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))), "bin", "cua.py")

# /Applications/ChatGPT.app is what the Codex desktop app installs itself as on
# this host (its CFBundleIdentifier is com.openai.codex, not com.openai.chat).


def codex_home():
    return os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")


# --------------------------------------------------------------------------
# vendored runtime
#
# The OpenAI binaries this needs are kept as copies in one per-user folder:
#
#     ~/.codex-computer-use/vendor/macos/Codex Computer Use.app   (SkyComputerUseService)
#     ~/.codex-computer-use/vendor/macos/bin/node_repl            (the signed peer the socket accepts)
#     ~/.codex-computer-use/vendor/macos/bin/node                 (the JS runtime node_repl spawns)
#
# Copying preserves the code signature, the application-group entitlement and the
# Designated Requirement, so the copies are interchangeable with the originals.
# --------------------------------------------------------------------------

VENDOR_SERVICE_SUBPATH = "Codex Computer Use.app"

# Where the runtime lives inside the Codex app bundle. vendor_fetch reads the
# same layout out of a downloaded archive.
CUA_NODE_REL = os.path.join("Contents", "Resources", "cua_node")
SERVICE_IN_CUA_NODE = os.path.join("lib", "node_modules", "@oai", "sky",
                                   VENDOR_SERVICE_SUBPATH)

# The one folder per user everything is kept in: the policy, approvals, audit log,
# screenshots and logs at its top, the runtime under vendor/. It is not under
# ~/.config because of that runtime: 200 MB of OpenAI's binaries do not belong among
# the dotfiles people sync and publish.
HOME_DIR = os.path.join(os.path.expanduser("~"), ".codex-computer-use")
VENDOR_HOME = HOME_DIR
# The runtime: where `--fetch-vendor` and `--install-vendor` write, and the only
# place it is looked for.
VENDOR_HOME_TREE = os.path.join(VENDOR_HOME, "vendor", "macos")


def vendor_search_paths():
    """Where a runtime is looked for: the per-user folder, nowhere else."""
    return [VENDOR_HOME_TREE]


def tree_complete(tree):
    """True when `tree` holds every piece of a runtime: service bundle, its binary,
    node_repl and node."""
    service = os.path.join(tree, VENDOR_SERVICE_SUBPATH)
    return (os.path.isdir(service)
            and os.path.isfile(os.path.join(service, "Contents", "MacOS",
                                            "SkyComputerUseService"))
            and os.path.isfile(os.path.join(tree, "bin", "node_repl"))
            and os.path.isfile(os.path.join(tree, "bin", "node")))


def vendor_dir(exclude=None):
    """Locate a complete vendored runtime tree, or None. `exclude` skips one tree."""
    skip = os.path.abspath(os.path.expanduser(exclude)) if exclude else None
    for path in vendor_search_paths():
        if path != skip and tree_complete(path):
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
            "usable": tree_complete(path),
        })
    return report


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
    """`Codex Computer Use.app` (SkyComputerUseService) in the runtime folder, whether
    or not it is there yet: the path also goes into error messages."""
    return os.path.join(VENDOR_HOME_TREE, VENDOR_SERVICE_SUBPATH)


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


def node_repl_command():
    """(the signed node_repl in the runtime folder, or None; the environment it needs)."""
    command, env = _vendored_node_repl()
    # Keep the caller's CODEX_HOME override available to the runtime.
    env.setdefault("CODEX_HOME", codex_home())
    return command, env


def _vendored_node_repl():
    command = vendored_bin("node_repl")
    node = vendored_bin("node") if command else None
    return command, ({"NODE_REPL_NODE_PATH": node} if node else {})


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
        HOME_DIR,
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


# The app a person edits the policy and the approvals in (app/ in the repository).
# Computer Use never drives it, whatever the policy says: an agent that could click
# through it would grant itself anything.
CONSOLE_BUNDLE_ID = "com.codex-computer-use.console"

DEFAULT_POLICY = {
    "mode": "allowlist",
    "allow": [],
    "deny": [],
    # "ask" mode asks in a dialog on screen; an unanswered one refuses after `timeout`
    # seconds. A plain yes lasts `temporary_minutes`; "always" goes on the allow list.
    "approvals": {"persist": True, "timeout": 120, "temporary_minutes": 30},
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
    path = policy_path()
    user = None
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                user = json.load(fh)
        except Exception as exc:  # malformed policy must not silently open up
            raise SystemExit("codex-computer-use: cannot read policy %s: %s" % (path, exc))
    return policy_from(user)


def policy_from(user):
    """The policy a stored object stands for: defaults filled in, values checked.

    Raises SystemExit, with the reason, for one the server refuses to start on.
    """
    policy = copy.deepcopy(DEFAULT_POLICY)
    if isinstance(user, dict):
        for key, value in user.items():
            if key in ("audit", "approvals") and isinstance(value, dict):
                policy[key].update(value)
            else:
                policy[key] = value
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
    policy["audit"] = _audit_rules(policy["audit"])
    return policy


def _audit_rules(value):
    """`audit` must be an object with boolean `enabled` and string (or null) `path`."""
    if not isinstance(value, dict):
        raise SystemExit("codex-computer-use: policy.audit must be an object")
    enabled = value.get("enabled", True)
    if not isinstance(enabled, bool):
        raise SystemExit("codex-computer-use: policy.audit.enabled must be a boolean")
    path = value.get("path")
    if path is not None and not isinstance(path, str):
        raise SystemExit("codex-computer-use: policy.audit.path must be a string")
    return dict(value, enabled=enabled, path=path)


def _screenshots_keep(value):
    """`screenshots_keep` as a count of zero or more; anything else stops startup."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise SystemExit("codex-computer-use: policy.screenshots_keep must be a whole "
                         "number of screenshots to keep (0 keeps all), got %r" % (value,))
    return value


def _approval_rules(value):
    """`approvals` with a timeout of 10..600 seconds and a temporary approval of
    1..1440 minutes. A `prompt` key an earlier version wrote is dropped: the question
    is always asked on screen."""
    if not isinstance(value, dict):
        raise SystemExit("codex-computer-use: policy.approvals must be an object")
    persist = value.get("persist", True)
    if not isinstance(persist, bool):
        raise SystemExit("codex-computer-use: policy.approvals.persist must be a boolean")
    rules = {key: held for key, held in value.items() if key != "prompt"}
    return dict(rules, persist=persist,
                timeout=_bounded(value, "timeout", 120, 10, 600),
                temporary_minutes=_bounded(value, "temporary_minutes", 30, 1, 1440))


def _bounded(section, key, default, low, high):
    held = section.get(key, default)
    if isinstance(held, bool) or not isinstance(held, int):
        raise SystemExit("codex-computer-use: policy.approvals.%s must be a whole number" % key)
    return min(max(held, low), high)


_HEX_DIGITS = frozenset("0123456789abcdef")
_FORBIDDEN_HOST = frozenset("%#/:<>?@[\\]^|")


def url_host(url):
    """Host of the http(s) page Chromium would load, or "" when uncertain or not http(s)."""
    text = str(url or "").strip()
    if not text or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in text):
        return ""
    if text[:7].isascii() and text[:7].lower() == "http://":
        rest = text[7:]
    elif text[:8].isascii() and text[:8].lower() == "https://":
        rest = text[8:]
    else:
        return ""
    cut = len(rest)
    for stop in ("/", "\\", "?", "#"):
        at = rest.find(stop)
        if 0 <= at < cut:
            cut = at
    authority = rest[:cut]
    if "@" in authority:
        authority = authority.rpartition("@")[2]
    if authority.startswith("["):
        close = authority.find("]")
        if close < 0:
            return ""
        tail = authority[close + 1:]
        if tail and (not tail.startswith(":") or not _valid_port(tail[1:])):
            return ""
        return _canonical_ipv6(authority[1:close])
    if ":" in authority:
        host, _, port = authority.partition(":")
        if ":" in port or not _valid_port(port):
            return ""
    else:
        host = authority
    return _plain_host(host)


def _valid_port(port):
    if not port:
        return True
    if len(port) > 5 or not all("0" <= ch <= "9" for ch in port):
        return False
    return int(port) <= 65535


def _canonical_ipv6(text):
    """`text` when it is an IPv6 address in Chromium's canonical spelling; "" otherwise."""
    if not text or any(ch not in _HEX_DIGITS and ch != ":" for ch in text):
        return ""
    if "::" in text:
        head, _, tail = text.partition("::")
        if "::" in tail:
            return ""
        left = head.split(":") if head else []
        right = tail.split(":") if tail else []
        if any(not part or len(part) > 4 for part in left + right):
            return ""
        missing = 8 - len(left) - len(right)
        if missing < 2:
            return ""
        groups = ([int(part, 16) for part in left] + [0] * missing
                  + [int(part, 16) for part in right])
    else:
        parts = text.split(":")
        if len(parts) != 8 or any(not part or len(part) > 4 for part in parts):
            return ""
        groups = [int(part, 16) for part in parts]
    best_start, best_len = -1, 0
    run_start, run_len = 0, 0
    for idx, value in enumerate(groups):
        if value == 0:
            if run_len == 0:
                run_start = idx
            run_len += 1
            if run_len >= 2 and run_len > best_len:
                best_start, best_len = run_start, run_len
        else:
            run_len = 0
    if best_start < 0:
        canonical = ":".join("%x" % value for value in groups)
    else:
        before = ":".join("%x" % value for value in groups[:best_start])
        after = ":".join("%x" % value for value in groups[best_start + best_len:])
        canonical = before + "::" + after
    return canonical if canonical == text else ""


def _plain_host(host):
    """ASCII domain lowered with trailing dots stripped, or canonical 4-octet IPv4."""
    if not host:
        return ""
    for ch in host:
        code = ord(ch)
        if code <= 0x20 or code >= 0x7F or ch in _FORBIDDEN_HOST:
            return ""
    host = host.lower().rstrip(".")
    if not host:
        return ""
    labels = host.split(".")
    last = labels[-1]
    is_ipv4 = all("0" <= ch <= "9" for ch in last) or (
        last.startswith("0x") and all(ch in _HEX_DIGITS for ch in last[2:])
    )
    if is_ipv4 and (len(labels) != 4 or not all(_ipv4_octet(part) for part in labels)):
        return ""
    return host


def _ipv4_octet(part):
    if not part or len(part) > 3 or not all("0" <= ch <= "9" for ch in part):
        return False
    if len(part) > 1 and part.startswith("0"):
        return False
    return int(part) <= 255


def _browser_rules(value):
    """The `browser` section as lower-case host patterns; a wrong shape stops startup."""
    if not isinstance(value, dict):
        raise SystemExit("codex-computer-use: policy.browser must be an object with "
                         "read/write/deny lists")
    rules = {}
    for name in BROWSER_LISTS:
        entries = value.get(name, [])
        if not isinstance(entries, list):
            raise SystemExit("codex-computer-use: policy.browser.%s must be a list of "
                             "host names" % name)
        patterns = []
        for entry in entries:
            pattern = _host_pattern(entry)
            if pattern is None:
                raise SystemExit("codex-computer-use: policy.browser.%s must contain host "
                                 "patterns or http(s) URLs, got %r" % (name, entry))
            if pattern and pattern not in patterns:
                patterns.append(pattern)
        rules[name] = patterns
    return rules


def _host_pattern(entry):
    """Normalise one browser list entry: "" when blank, None when refused."""
    if not isinstance(entry, str):
        return None
    text = entry.strip()
    if not text:
        return ""
    if "://" in text:
        host = url_host(text)
        return host if host and "*" not in host else None
    if text == "*":
        return "*"
    wildcard = text.startswith("*.")
    body = text[2:] if wildcard else text
    if "*" in body:
        return None
    if wildcard:
        if body.startswith("."):
            return None
    elif ":" not in body:
        body = body.lstrip(".")
        if not body:
            return None
    host = _canonical_ipv6(body) if ":" in body else _plain_host(body)
    if not host:
        return None
    return ("*." + host) if wildcard else host


def stored_policy():
    """(what the policy file holds, None), or (None, why it cannot be read).

    No file is an empty object: the defaults apply.
    """
    path = policy_path()
    if not os.path.isfile(path):
        return {}, None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            stored = json.load(fh)
    except Exception as exc:
        return None, "cannot read policy %s: %s" % (path, exc)
    if not isinstance(stored, dict):
        return None, "policy %s does not hold a JSON object" % path
    return stored, None


def write_policy(stored):
    """Check a policy object, then put it in the policy file in one step.

    Returns the policy it stands for. Raises SystemExit, leaving the file alone, for
    an object the server would refuse to start on, and for a list or setting of the
    wrong kind, which the server would quietly read as empty or as the default.
    """
    if not isinstance(stored, dict):
        raise SystemExit("codex-computer-use: a policy is a JSON object")
    for key in ("allow", "deny", "screen_deny"):
        value = stored.get(key, [])
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise SystemExit("codex-computer-use: policy.%s must be a list of app names "
                             "or bundle identifiers" % key)
    if "screenshots" in stored and stored["screenshots"] not in ("image", "text", "both", "off"):
        raise SystemExit("codex-computer-use: policy.screenshots must be image|text|both|off, "
                         "got %r" % (stored["screenshots"],))
    for key in ("audit", "approvals"):
        if key in stored and not isinstance(stored[key], dict):
            raise SystemExit("codex-computer-use: policy.%s must be an object" % key)
    policy = policy_from(stored)
    # The settings in the order the defaults list them, then whatever else it holds.
    ordered = {key: stored[key] for key in DEFAULT_POLICY if key in stored}
    ordered.update(stored)
    stored = ordered
    path = policy_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(stored, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, path)
    return policy


def add_to_policy(name, entry, section=None):
    """Add `entry` to one list in the policy file, leaving everything else in it alone:
    `allow`, or `read` / `write` under `browser` (`section`). Returns the policy the
    file then stands for.

    Raises SystemExit when the file cannot be read as it is or would be refused with
    the entry in it, OSError when it cannot be written.
    """
    stored, error = stored_policy()
    if error:
        raise SystemExit("codex-computer-use: " + error)
    holder = stored
    if section:
        holder = stored.setdefault(section, {})
        if not isinstance(holder, dict):
            raise SystemExit("codex-computer-use: policy.%s must be an object" % section)
    entries = holder.setdefault(name, [])
    if not isinstance(entries, list):
        raise SystemExit("codex-computer-use: policy.%s must be a list" % name)
    if str(entry).lower() in (str(held).lower() for held in entries):
        return policy_from(stored)
    entries.append(entry)
    return write_policy(stored)


def approvals_path():
    return os.path.join(state_dir(), "approvals.json")


def load_approvals():
    """{key: {"until": epoch}}: the temporary approvals on file. Anything else in
    there (an earlier version kept "always" answers in it) is not an approval."""
    try:
        with open(approvals_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    return {key: held for key, held in data.items() if isinstance(held, dict)}


def approval_active(value):
    """An approval in force: {"until": epoch} until that moment; "accepted", which is
    only ever held in memory, for as long as the process."""
    if value == "accepted":
        return True
    if not isinstance(value, dict):
        return False
    try:
        return float(value.get("until", 0)) > time.time()
    except (TypeError, ValueError):
        return False


def save_approval(key, decision):
    """Record {"until": epoch} for `key`, dropping the ones that have run out."""
    data = {k: v for k, v in load_approvals().items() if approval_active(v)}
    data[key] = decision
    tmp = approvals_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, sort_keys=True)
    os.replace(tmp, approvals_path())


def remove_approvals(keys=None):
    """Forget the approvals stored under `keys`, or every one; returns those removed."""
    stored = load_approvals()
    gone = sorted(stored) if keys is None else sorted({key for key in keys if key in stored})
    if not gone:
        return []
    left = {key: value for key, value in stored.items() if key not in gone}
    tmp = approvals_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(left, fh, indent=2, sort_keys=True)
    os.replace(tmp, approvals_path())
    return gone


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
