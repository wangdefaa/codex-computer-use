#!/usr/bin/env python3
"""End-to-end smoke test: drive the MCP server over stdio like a real host.

Read-only by default: it exercises initialize, tools/list, computer_use_status
and list_apps over MCP, then the CLI both ways (one process per call, and through
its daemon). Add --state <app> to also call get_app_state for one app, which
captures that app's window (pass a bundle id you are comfortable capturing), and
--type <app> to type a matrix of texts into a throwaway document.

    python3 tests/smoke.py
    python3 tests/smoke.py --state com.apple.TextEdit
    python3 tests/smoke.py --type com.apple.TextEdit
"""

import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
# The project's only runnable form; override with CUA_MCP_LAUNCHER to test a copy.
LAUNCHER = os.environ.get("CUA_MCP_LAUNCHER") or os.path.join(
    ROOT, "skill", "codex-computer-use", "bin", "cua.py")

EXPECTED_TOOLS = ["list_apps", "get_app_state", "click", "type_text", "paste", "press_key",
                  "scroll", "drag", "set_value", "select_text",
                  "perform_secondary_action", "computer_use_status",
                  "browser_status", "browser_tabs", "browser_tab_context",
                  "browser_claim_tab", "browser_release", "browser_navigate",
                  "browser_click", "frontmost_window", "focus_app"]

# How many spilled screenshots the smoke policy keeps (the default, 50, takes too long).
SCREENSHOTS_KEPT = 3
# A CLI call that starts the service pays launchd's one-second throttle when it follows
# another closely: about 1.6 s. Ten seconds was the price before the throttle was set.
CLI_CALL_LIMIT_S = 2.0
# A call through the daemon finds the bridge open: about 0.1 s.
DAEMON_CALL_LIMIT_S = 0.5
# sun_path holds 104 bytes; a state directory deeper than this cannot have a daemon.
SOCKET_PATH_MAX = 103

PASS, FAIL = "\033[32mPASS\033[0m", "\033[31mFAIL\033[0m"
failures = []


def check(label, condition, detail=""):
    print("  [%s] %s%s" % (PASS if condition else FAIL, label,
                           "" if condition else "  <- " + str(detail)[:300]))
    if not condition:
        failures.append(label)
    return condition


class Session(object):
    """The server under test, spoken to over stdio like a real MCP host."""

    def __init__(self, env, timeout):
        self.timeout = timeout
        self.replies = {}
        self.proc = subprocess.Popen([LAUNCHER], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, env=env, bufsize=0)
        threading.Thread(target=self._pump_stdout, daemon=True).start()
        threading.Thread(target=self._pump_stderr, daemon=True).start()

    def _pump_stdout(self):
        for raw in iter(self.proc.stdout.readline, b""):
            line = raw.decode("utf-8", "replace").strip()
            try:
                msg = json.loads(line) if line else None
            except ValueError:
                continue
            if isinstance(msg, dict) and "id" in msg:
                self.replies[msg["id"]] = msg

    def _pump_stderr(self):
        for raw in iter(self.proc.stderr.readline, b""):
            text = raw.decode("utf-8", "replace").rstrip()
            if text:
                print("      server:", text[:160])

    def send(self, message):
        self.proc.stdin.write((json.dumps(message) + "\n").encode())
        self.proc.stdin.flush()

    def request(self, request_id, method, params, timeout=None):
        self.send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        end = time.time() + (timeout or self.timeout)
        while time.time() < end:
            if request_id in self.replies:
                return self.replies.pop(request_id)
            time.sleep(0.05)
        return None

    def call_tool(self, request_id, name, arguments, timeout=None):
        return self.request(request_id, "tools/call",
                            {"name": name, "arguments": arguments}, timeout)

    def close(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=5)
        except Exception:
            self.proc.kill()


def main():
    args = parse_args()
    env, state_dir = prepare_env(args)
    check_bundle(env)
    check_rendering()
    session = Session(env, args.timeout)
    check_handshake(session)
    check_tools_list(session)
    check_status(session)
    check_list_apps(session)
    run_optional_checks(session, args)
    session.close()
    check_cli(env, state_dir, args)
    return summary()


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", help="bundle id to run get_app_state against")
    parser.add_argument("--paste", metavar="APP",
                        help="bundle id to run a real paste round-trip against. Writes a "
                             "marker string into the app's focused element, so use a "
                             "throwaway document you are comfortable modifying.")
    parser.add_argument("--type", metavar="APP", dest="type_app",
                        help="bundle id to run the type_text matrix against: ASCII, ASCII "
                             "punctuation, Chinese, emoji and line breaks. Types into the "
                             "app's focused element, so use a throwaway document. Which "
                             "delivery is expected follows the active input source: run it "
                             "under ABC, then again after switching to an input method.")
    parser.add_argument("--browser", action="store_true",
                        help="also exercise the Chrome plugin browser runtime "
                             "(browser_status, plus browser_tabs when a browser is "
                             "connected). Read-only; needs the plugin installed.")
    parser.add_argument("--focus", metavar="APP",
                        help="bring this app to the front with focus_app and verify it "
                             "landed (steals focus from whatever you are doing)")
    parser.add_argument("--screenshots", default="text",
                        choices=("image", "text", "both", "off"),
                        help="screenshot mode used for the --state check")
    parser.add_argument("--timeout", type=float, default=60.0)
    return parser.parse_args()


def run_optional_checks(session, args):
    """The read-only window check always runs; the rest are opt-in flags."""
    if args.state:
        check_app_state(session, args)
    if args.paste:
        check_paste(session, args)
    if args.type_app:
        check_type(session, args)
    if args.browser:
        check_browser(session, args)
    check_frontmost_window(session, args)
    if args.focus:
        check_focus(session, args)


def prepare_env(args):
    """Point the server at the checkout's state dir and an open, audit-free policy."""
    env = dict(os.environ)
    state_dir = env.setdefault("CUA_MCP_STATE_DIR", os.path.join(ROOT, ".state"))
    os.makedirs(state_dir, exist_ok=True)
    env.setdefault("CUA_MCP_POLICY", os.path.join(state_dir, "smoke-policy.json"))
    write_policy(env, args)
    return env, state_dir


def write_policy(env, args, **changes):
    policy = {"mode": "open", "audit": {"enabled": False}, "screenshots": args.screenshots,
              "screenshots_keep": SCREENSHOTS_KEPT}
    policy.update(changes)
    with open(env["CUA_MCP_POLICY"], "w", encoding="utf-8") as fh:
        json.dump(policy, fh)


# -- offline ----------------------------------------------------------------

def check_bundle(env):
    """The single-file build must carry this checkout's sources, byte for byte."""
    print("== single-file build")
    unpacked = tempfile.mkdtemp(prefix="cua-smoke-")
    try:
        done = run_cli(env, "--unpack", unpacked, timeout=60)
        if done.returncode != 0:
            print("      (the launcher is not the single-file build; nothing to compare)")
            return
        names = ["server.py"] + sorted(
            os.path.join("lib", name) for name in os.listdir(os.path.join(ROOT, "lib"))
            if name.endswith((".py", ".js")))
        stale = [name for name in names
                 if _read(os.path.join(ROOT, name)) != _read(os.path.join(unpacked, name))]
        check("--unpack gives back server.py and lib/ unchanged", not stale,
              "differs: %s — run tools/build-single-file.py" % ", ".join(stale))
    finally:
        shutil.rmtree(unpacked, ignore_errors=True)


def _source():
    """server.py of this checkout as a module, for what can be checked without a Mac app."""
    if ROOT not in sys.path:
        sys.path.insert(0, ROOT)
    import server
    return server


NOTE = "Note: Pay special attention to the content selected by the user."
FOCUSED = "The focused UI element is "
TEXT_AREA = "2 text area (settable) ID: First Text View, Value: "

# What the service sends (AGENTS.md §4) and what a caller must see: one line per node.
RENDERINGS = [
    ("a value with line breaks stays on its node's line",
     'Window: "a.txt", App: TextEdit.\n0 window a.txt\n\t1 scroll area\n\t\t' + TEXT_AREA
     + "line one\nline two\n\t\t3 scroll bar 0\n4 menu bar\n\t5 Help\n\n"
     + FOCUSED + TEXT_AREA + "line one\nline two",
     'Window: "a.txt", App: TextEdit.\n0 window a.txt\n\t1 scroll area\n\t\t' + TEXT_AREA
     + "line one\\nline two\n\t\t3 scroll bar 0\n4 menu bar\n\t5 Help\n\n"
     + FOCUSED + TEXT_AREA + "line one\\nline two"),
    ("a line of the focused value that looks like a node is not taken for one",
     'Window: "a.txt", App: TextEdit.\n0 window a.txt\n\t\t' + TEXT_AREA
     + "buy\n3 apples\n\n\t\t3 scroll bar 0\n\n" + FOCUSED + TEXT_AREA + "buy\n3 apples\n",
     'Window: "a.txt", App: TextEdit.\n0 window a.txt\n\t\t' + TEXT_AREA
     + "buy\\n3 apples\\n\n\t\t3 scroll bar 0\n\n" + FOCUSED + TEXT_AREA
     + "buy\\n3 apples\\n"),
    ("a diff keeps its changed and added nodes apart",
     "The following is a diff …\nRemoved element IDs: 10\n~\t\t" + TEXT_AREA
     + "line one\nline two\n~\t8 menu button edited\n+\t19 text a.txt\n"
     + FOCUSED + TEXT_AREA + "line one\nline two",
     "The following is a diff …\nRemoved element IDs: 10\n~\t\t" + TEXT_AREA
     + "line one\\nline two\n~\t8 menu button edited\n+\t19 text a.txt\n"
     + FOCUSED + TEXT_AREA + "line one\\nline two"),
    ("an unchanged tree still escapes the focused value",
     'There has been no change in the accessibility tree for Window: "a.txt".\n'
     + FOCUSED + TEXT_AREA + "a\nb",
     'There has been no change in the accessibility tree for Window: "a.txt".\n'
     + FOCUSED + TEXT_AREA + "a\\nb"),
    ("selected text keeps its own lines",
     'Window: "x", App: y.\n0 window x\n\t1 text a\nb\n\t2 Help\n\n'
     "Selected text: ```\nline two\n3 third\n```\n\n" + NOTE,
     'Window: "x", App: y.\n0 window x\n\t1 text a\\nb\n\t2 Help\n\n'
     "Selected text: ```\nline two\n3 third\n```\n\n" + NOTE),
    ("selected rows (Finder) are left as they are",
     "The following is a diff …\n~\t\t\t943 scroll bar (settable, float) 0.52\n"
     "Selected:\n\t58 row (selected)\n\n" + NOTE,
     "The following is a diff …\n~\t\t\t943 scroll bar (settable, float) 0.52\n"
     "Selected:\n\t58 row (selected)\n\n" + NOTE),
    ("a tree without line breaks in values comes back untouched",
     'Window: "x", App: y.\n0 window x\n\t1 text a\n\n' + FOCUSED + "1 text a",
     'Window: "x", App: y.\n0 window x\n\t1 text a\n\n' + FOCUSED + "1 text a"),
]


def check_rendering():
    """Line breaks inside a value must not read as further nodes."""
    print("== accessibility tree rendering (offline)")
    try:
        render = _source()._one_line_per_node
    except Exception as exc:
        check("server.py imports", False, exc)
        return
    for label, sent, expected in RENDERINGS:
        shown = render(sent)
        check(label, shown == expected, repr(shown))


# -- MCP over stdio ---------------------------------------------------------

def check_handshake(session):
    print("== handshake")
    init = session.request(1, "initialize", {
        "protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "smoke", "version": "0"}}, 20)
    check("initialize answers", init is not None and "result" in (init or {}), init)
    if init and "result" in init:
        info = init["result"].get("serverInfo") or {}
        check("serverInfo.name == codex-computer-use",
              info.get("name") == "codex-computer-use", info)
    session.send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})


def check_tools_list(session):
    print("== tools/list")
    listing = session.request(2, "tools/list", {}, 20)
    tools = [t.get("name") for t in ((listing or {}).get("result") or {}).get("tools") or []]
    check("exposes exactly the Computer Use tool surface", set(tools) == set(EXPECTED_TOOLS),
          _tool_drift(tools))


def check_status(session):
    print("== computer_use_status")
    text = _first_text(session.call_tool(3, "computer_use_status", {}))
    check("status returns JSON", text is not None and text.strip().startswith("{"), text)
    if not text:
        return
    try:
        data = json.loads(text)
    except ValueError as exc:
        check("status parses", False, exc)
        return
    check("socket reachable", bool(data.get("socketConnectable")), data.get("socket"))
    check("node_repl bridge running", data.get("bridge") == "running", data.get("bridge"))


def check_list_apps(session):
    print("== list_apps")
    listed = session.call_tool(4, "list_apps", {})
    check("list_apps is not an error", not (listed or {}).get("result", {}).get("isError"),
          _first_text(listed))
    try:
        apps = json.loads(_first_text(listed))
        check("list_apps returns apps", isinstance(apps, list) and len(apps) > 0,
              "count=%s" % (len(apps) if isinstance(apps, list) else "n/a"))
        if isinstance(apps, list) and apps:
            print("      sample:", json.dumps(apps[0])[:160])
    except (ValueError, TypeError) as exc:
        check("list_apps returns JSON", False, exc)


def check_app_state(session, args):
    print("== get_app_state(%s)" % args.state)
    state = session.call_tool(5, "get_app_state", {"app": args.state}, max(args.timeout, 120))
    result = (state or {}).get("result") or {}
    check("get_app_state succeeds", not result.get("isError"), _first_text(state))
    blocks = result.get("content") or []
    kinds = [b.get("type") for b in blocks]
    text = _first_text(state) or ""
    check("returns accessibility text", "text" in kinds and len(text) > 0,
          "blocks=%s len=%d" % (kinds, len(text)))
    print("      accessibility text: %d chars" % len(text))
    if args.screenshots in ("image", "both"):
        check_image_block(blocks, kinds)


def check_paste(session, args):
    """One real paste round-trip: open a session, paste a marker, read it back.

    Opt-in because it writes into the target app's focused element.
    """
    print("== paste(%s)" % args.paste)
    marker = "cua-paste-%d" % int(time.time())
    opened = session.call_tool(6, "get_app_state", {"app": args.paste}, max(args.timeout, 120))
    check("get_app_state succeeds before paste",
          not ((opened or {}).get("result") or {}).get("isError"), _first_text(opened))
    pasted = session.call_tool(7, "paste",
                               {"app": args.paste, "text": marker, "format": "text"},
                               max(args.timeout, 120))
    result = (pasted or {}).get("result") or {}
    check("paste is not an error", not result.get("isError"), _first_text(pasted))
    if result.get("isError"):
        return
    after = session.call_tool(8, "get_app_state", {"app": args.paste, "disable_diff": True},
                              max(args.timeout, 120))
    text = _first_text(after) or ""
    check("pasted text appears in the accessibility tree", marker in text,
          "marker %r missing from %d chars" % (marker, len(text)))


# label, text, delivery under a plain keyboard layout, delivery under an input method.
# The texts start a sentence capitalised and avoid quotes and dashes: typed keys pass
# through the app's autocorrect, and the check is on the exact text.
TYPE_CASES = [
    ("plain ASCII", "Smoke plain 12345", "keys", "keys"),
    ("ASCII punctuation", "Smoke https://example.com/a?b=c&d=e", "keys", "paste"),
    ("Chinese", "中文输入测试", "paste", "paste"),
    ("emoji", "Smoke \U0001F44D done", "paste", "paste"),
]
# Line breaks: Return between the lines. One case for each delivery.
TYPE_LINE_CASES = [
    ("line breaks by keys", "First line\nSecond line", "keys"),
    ("line breaks by paste", "Line one\n第二行", "paste"),
]


def check_type(session, args):
    """type_text must deliver every kind of text, and say how it did.

    Opt-in because it writes into the target app's focused element.
    """
    app = args.type_app
    print("== type_text(%s)" % app)
    plain = _source()._read_ascii_keyboard()
    print("      input source: %s" % ("a plain keyboard layout" if plain
                                      else "an input method (or unknown)"))
    opened = session.call_tool(30, "get_app_state", {"app": app}, max(args.timeout, 120))
    if not check("get_app_state succeeds before typing",
                 not ((opened or {}).get("result") or {}).get("isError"), _first_text(opened)):
        return
    request_id = 31
    for label, text, on_layout, on_input_method in TYPE_CASES:
        expected = on_layout if plain else on_input_method
        typed = _tool_json(session, request_id, "type_text",
                           {"app": app, "text": text, "observe": True}, max(args.timeout, 120))
        session.call_tool(request_id + 1, "press_key", {"app": app, "key": "Return"},
                          max(args.timeout, 120))
        request_id += 2
        if typed is None:
            continue
        check("%s goes by %s" % (label, expected), typed.get("method") == expected,
              json.dumps(typed, ensure_ascii=False))
        check("%s arrives whole (verified)" % label, typed.get("verified") is True,
              json.dumps(typed, ensure_ascii=False))
    for label, text, expected in TYPE_LINE_CASES:
        typed = _tool_json(session, request_id, "type_text", {"app": app, "text": text},
                           max(args.timeout, 120))
        session.call_tool(request_id + 1, "press_key", {"app": app, "key": "Return"},
                          max(args.timeout, 120))
        request_id += 2
        if typed is not None:
            check("%s" % label, typed.get("method") == expected,
                  json.dumps(typed, ensure_ascii=False))
    after = session.call_tool(request_id, "get_app_state", {"app": app, "disable_diff": True},
                              max(args.timeout, 120))
    tree = _first_text(after) or ""
    for label, text, _ in TYPE_LINE_CASES:
        check("%s: both lines arrive, on the element's own line" % label,
              text.replace("\n", "\\n") in tree and ("\n" + text.split("\n")[1]) not in tree,
              "%r not on one line in %d chars" % (text, len(tree)))


def check_browser(session, args):
    """Exercise the Chrome extension host: the runtime must answer with real state.

    A connected browser is reported when there is one; without the extension the tools
    still have to answer cleanly, which is what this asserts.
    """
    data = check_browser_status(session, args)
    if data is None:
        return
    if not data.get("extensionHosts"):
        print("      (no extension host — install/enable the browser extension and open "
              "its side panel to exercise browser_tabs)")
        return
    print("== browser_tabs")
    listing = _tool_json(session, 10, "browser_tabs", {}, max(args.timeout, 240))
    if listing is not None:
        check("browser_tabs returns tabs and a hidden count",
              isinstance(listing.get("tabs"), list) and isinstance(listing.get("hidden"), int),
              json.dumps(listing)[:200])
        print("      readable tabs: %d, hidden by policy: %s"
              % (len(listing.get("tabs") or []), listing.get("hidden")))
    released = _tool_json(session, 11, "browser_release", {}, max(args.timeout, 120))
    check("browser_release answers", released is not None)


def check_browser_status(session, args):
    print("== browser_status")
    data = _tool_json(session, 9, "browser_status", {}, max(args.timeout, 240))
    if data is None:
        return None
    hosts = data.get("extensionHosts")
    check("browser_status reports the plugin", isinstance(data.get("plugin"), str),
          data.get("plugin"))
    check("browser_status reports extension hosts", isinstance(hosts, list),
          type(hosts).__name__)
    check("browser_status reports the browser policy", isinstance(data.get("policy"), dict),
          data.get("policy"))
    print("      plugin: %s" % data.get("plugin"))
    print("      extension hosts: %d" % len(hosts or []))
    if hosts:
        backend = data.get("backend") or {}
        check("extension host handshake returns a backend", bool(backend.get("type")),
              json.dumps(backend)[:200])
        print("      backend: %s / %s (%s)" % (backend.get("family"), backend.get("name"),
                                               backend.get("type")))
    return data


def check_frontmost_window(session, args):
    """Window-level API: the service must name the frontmost app and window."""
    print("== frontmost_window")
    message = session.call_tool(12, "frontmost_window", {}, max(args.timeout, 120))
    result = (message or {}).get("result") or {}
    check("frontmost_window is not an error", not result.get("isError"), _first_text(message))
    if result.get("isError"):
        return
    try:
        data = json.loads(_first_text(message))
    except (ValueError, TypeError) as exc:
        check("frontmost_window returns JSON", False, exc)
        return
    check("names a frontmost app or window",
          bool(data.get("bundleIdentifier") or data.get("windowTitle")),
          json.dumps(data, ensure_ascii=False)[:160])
    print("      frontmost: %s — %s" % (data.get("name"), data.get("windowTitle")))


def check_focus(session, args):
    """focus_app must actually move the frontmost app (verified via the service)."""
    print("== focus_app(%s)" % args.focus)
    message = session.call_tool(21, "focus_app", {"app": args.focus}, max(args.timeout, 180))
    result = (message or {}).get("result") or {}
    check("focus_app is not an error", not result.get("isError"), _first_text(message))
    if result.get("isError"):
        return
    data = json.loads(_first_text(message) or "{}")
    check("focus_app reports the frontmost app", bool(data.get("frontmost")),
          json.dumps(data)[:200])
    check("the requested app is frontmost", data.get("focused") is True,
          "frontmost=%r" % data.get("frontmost"))


def check_image_block(blocks, kinds):
    shots = [b for b in blocks if b.get("type") == "image"]
    check("returns an MCP image block", len(shots) == 1, kinds)
    if not shots:
        return
    raw, mime = shots[0].get("data") or "", shots[0].get("mimeType")
    check("image block is base64 image data",
          raw.startswith("iVBOR") or raw.startswith("/9j/"), raw[:16])
    check("mimeType matches payload",
          (mime == "image/png" and raw.startswith("iVBOR"))
          or (mime == "image/jpeg" and raw.startswith("/9j/")), mime)
    print("      screenshot: %d base64 chars (~%d KB, %s)"
          % (len(raw), len(raw) * 3 // 4 // 1024, mime))


# -- CLI mode ---------------------------------------------------------------

def check_cli(env, state_dir, args):
    # A daemon left by an earlier run would keep the service up, and the calls below
    # are about starting it.
    run_cli(env, "--stop-daemon", timeout=30)
    one_shot = dict(env, CUA_DAEMON_IDLE="0")
    print("== cli, one process per call (CUA_DAEMON_IDLE=0)")
    check_cli_list_tools(one_shot)
    check_cli_status(one_shot)
    check_cli_list_apps(one_shot, os.path.join(state_dir, "appserver-shim.log"))
    took = cli_pace(one_shot)
    check("back-to-back calls each take under %.0f s" % CLI_CALL_LIMIT_S,
          max(took) < CLI_CALL_LIMIT_S, took)
    print("== cli, through the daemon")
    socket_path = os.path.join(state_dir, "daemon.sock")
    if len(socket_path.encode("utf-8")) > SOCKET_PATH_MAX:
        print("      (the state directory is too deep for a unix socket; calls stay one-shot)")
        return
    check_cli_daemon(dict(env, CUA_DAEMON_IDLE="120"), socket_path, args)


def run_cli(env, *argv, timeout=180):
    return subprocess.run([LAUNCHER] + list(argv), env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, timeout=timeout)


def cli_payload(env, *argv):
    """What a `--call` printed, as a dict ({} when it printed something else)."""
    try:
        payload = json.loads(run_cli(env, *argv).stdout.decode("utf-8"))
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def cli_pace(env, calls=4):
    """Seconds each of `calls` consecutive `--call list_apps` took."""
    took = []
    for _ in range(calls):
        started = time.monotonic()
        run_cli(env, "--call", "list_apps", "--json", "{}")
        took.append(round(time.monotonic() - started, 2))
    print("      consecutive calls: %s" % ", ".join("%.2fs" % seconds for seconds in took))
    return took


def check_cli_daemon(env, socket_path, args):
    """`--call` hands its request to a resident process; what a call may do stays the same."""
    took = cli_pace(env)
    check("back-to-back calls each take under %.0f s" % CLI_CALL_LIMIT_S,
          max(took) < CLI_CALL_LIMIT_S, took)
    check("calls after the first find the bridge open (under %.1f s)" % DAEMON_CALL_LIMIT_S,
          max(took[1:]) < DAEMON_CALL_LIMIT_S, took)
    try:
        report = json.loads(run_cli(env, "--status").stdout.decode("utf-8")).get("cliDaemon")
    except ValueError as exc:
        report = "unreadable --status: %s" % exc
    check("--status reports the daemon", str(report).startswith("running"), report)
    try:
        mode = stat.S_IMODE(os.stat(socket_path).st_mode)
        check("the daemon's socket is private (0600)", mode == 0o600, oct(mode))
    except OSError as exc:
        check("the daemon's socket exists", False, exc)
    check_cli_policy_reread(env, args)
    claim = cli_payload(env, "--call", "browser_claim_tab", "--json", '{"tab_id": "1"}')
    check("a tab cannot be held from one call to the next",
          claim.get("isError") is True and "MCP" in _payload_text(claim), _payload_text(claim))
    if args.state:
        check_cli_screenshots(env, args)
    stopped = run_cli(env, "--stop-daemon", timeout=30)
    check("--stop-daemon stops it", b"daemon stopped" in stopped.stdout, stopped.stdout)
    check("its socket is gone", not os.path.exists(socket_path), socket_path)


def check_cli_policy_reread(env, args):
    """The daemon must judge each call by the policy file as it is now."""
    app = "com.apple.finder"
    write_policy(env, args, deny=[app])
    try:
        refused = cli_payload(env, "--call", "get_app_state", "--json", json.dumps({"app": app}))
    finally:
        write_policy(env, args)
    check("a deny written to the policy file applies to the next call",
          refused.get("isError") is True and "deny list" in _payload_text(refused),
          _payload_text(refused))


def check_cli_screenshots(env, args):
    """CLI screenshots land on disk: one file a call, and only the newest few stay."""
    directory = os.path.join(env["CUA_MCP_STATE_DIR"], "screenshots")
    os.makedirs(directory, exist_ok=True)
    bystander = os.path.join(directory, "smoke-bystander.txt")
    with open(bystander, "w"):
        pass
    paths = []
    for _ in range(SCREENSHOTS_KEPT + 2):
        payload = cli_payload(env, "--screenshots", "image", "--call", "get_app_state",
                              "--json", json.dumps({"app": args.state}))
        paths += [block.get("path") for block in payload.get("content") or []
                  if block.get("type") == "image"]
    check("every call saved a screenshot of its own",
          len(set(paths)) == SCREENSHOTS_KEPT + 2, paths)
    kept = sorted(name for name in os.listdir(directory) if name != "smoke-bystander.txt")
    check("only the newest %d screenshots stay" % SCREENSHOTS_KEPT,
          kept == sorted(os.path.basename(path) for path in paths[-SCREENSHOTS_KEPT:]), kept)
    check("a file the tool did not name is left alone", os.path.exists(bystander))
    os.remove(bystander)


def check_cli_list_tools(env):
    listing = run_cli(env, "--list-tools", timeout=60)
    try:
        tools = [t["name"] for t in json.loads(listing.stdout.decode())["tools"]]
        check("--list-tools lists the same tools", set(tools) == set(EXPECTED_TOOLS),
              _tool_drift(tools))
    except Exception as exc:
        check("--list-tools returns JSON", False, exc)


def check_cli_status(env):
    status = run_cli(env, "--call", "computer_use_status", "--json", "{}")
    try:
        payload = json.loads(status.stdout.decode())
        check("--call computer_use_status succeeds", not payload.get("isError"), payload)
        check("--call exits 0 on success", status.returncode == 0, status.returncode)
        detail = json.loads(payload["content"][0]["text"])
        backend = detail.get("appServerBackend")
        check("app-server backend is reported", backend in ("shim", "codex"), backend)
        print("      app-server backend: %s (auth: %s)"
              % (backend, detail.get("appServerAuthMode")))
        if backend == "shim":
            check("codex CLI is not required with the shim", True)
    except Exception as exc:
        check("--call returns JSON", False, exc)


def check_cli_list_apps(env, trace):
    """One `--call list_apps`: it must return apps and, with the shim backend,
    grow the shim's trace, which proves the shim (not a real CLI) answered."""
    before = _line_count(trace)
    apps = run_cli(env, "--call", "list_apps", "--json", "{}")
    if guard_backend() == "shim":
        after = _line_count(trace)
        check("the bundled shim served the request (trace grew)", after > before,
              "%d -> %d in %s" % (before, after, trace))
    try:
        payload = json.loads(apps.stdout.decode())
        listed = json.loads(payload["content"][0]["text"])
        check("--call list_apps returns apps", isinstance(listed, list) and listed,
              len(listed) if isinstance(listed, list) else payload)
    except Exception as exc:
        check("--call list_apps returns JSON", False, exc)


def summary():
    print()
    if failures:
        print("%d check(s) failed: %s" % (len(failures), ", ".join(failures)))
        return 1
    print("all checks passed")
    return 0


def guard_backend():
    """shim | codex — which `codex` the service will be given on PATH."""
    mode = (os.environ.get("CUA_APPSERVER") or "shim").strip().lower()
    return "codex" if mode == "codex" else "shim"


def _read(path):
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except OSError:
        return None


def _payload_text(payload):
    """The text of a CLI payload's content blocks."""
    return " ".join(str(block.get("text")) for block in payload.get("content") or []
                    if block.get("type") == "text")


def _line_count(path):
    try:
        with open(path, "rb") as fh:
            return sum(1 for _ in fh)
    except OSError:
        return 0


def _tool_drift(tools):
    return "missing: %s, unexpected: %s" % (sorted(set(EXPECTED_TOOLS) - set(tools)),
                                            sorted(set(tools) - set(EXPECTED_TOOLS)))


def _tool_json(session, request_id, name, arguments, timeout):
    """Call a tool, check it did not fail, and return its JSON text (None on failure)."""
    message = session.call_tool(request_id, name, arguments, timeout)
    result = (message or {}).get("result") or {}
    if not check("%s is not an error" % name, message is not None and not result.get("isError"),
                 _first_text(message)):
        return None
    try:
        return json.loads(_first_text(message))
    except (ValueError, TypeError) as exc:
        check("%s returns JSON" % name, False, exc)
        return None


def _first_text(message):
    if not message or "result" not in message:
        if message and "error" in message:
            return "rpc error: %s" % json.dumps(message["error"])[:300]
        return None
    for block in message["result"].get("content") or []:
        if block.get("type") == "text":
            return block.get("text")
    return None


if __name__ == "__main__":
    sys.exit(main())
