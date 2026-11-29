#!/usr/bin/env python3
"""End-to-end smoke test: drive the MCP server over stdio like a real host.

Read-only by default: it exercises initialize, tools/list, computer_use_status
and list_apps over MCP, then the CLI both ways (one process per call, and through
its daemon). Add --state <app> to also call get_app_state for one app, which
captures that app's window (pass a bundle id you are comfortable capturing), and
--type <app> to type a matrix of texts into a throwaway document.

    python3 tests/smoke.py
    python3 tests/smoke.py --offline            (what needs no service: CI runs this)
    python3 tests/smoke.py --offline --native "$NAT"
                                                (also hold the Swift engine, the built `cua`,
                                                 against this one)
    python3 tests/smoke.py --state com.apple.TextEdit
    python3 tests/smoke.py --type com.apple.TextEdit
"""

import argparse
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SKILL = os.path.join(ROOT, "skill", "codex-computer-use")
# The engine's sources, imported here for what can be checked without the service.
ENGINE = os.path.join(SKILL, "engine")
# What people and hosts run; override with CUA_MCP_LAUNCHER to test another copy.
LAUNCHER = os.environ.get("CUA_MCP_LAUNCHER") or os.path.join(SKILL, "bin", "cua.py")

# The skill folder is copied around as it is: leave no bytecode in it.
sys.dont_write_bytecode = True
sys.path.insert(0, ENGINE)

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

    def __init__(self, env, timeout, program=None):
        self.timeout = timeout
        self.replies = {}
        self.proc = subprocess.Popen(program or [LAUNCHER], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                                     bufsize=0)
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
    check_layout(env)
    check_rendering()
    check_console_refused()
    check_approval_dialog()
    check_always_allow()
    check_denied_sites()
    check_runtime_kept()
    if args.native:
        check_native(args.native)
    if args.offline:
        return summary()
    session = Session(env, args.timeout)
    check_handshake(session)
    check_tools_list(session)
    check_status(session)
    check_list_apps(session)
    run_optional_checks(session, env, args)
    session.close()
    check_cli(env, state_dir, args)
    if args.native:
        check_native_live(env, state_dir, args)
    if args.console:
        check_console()
    return summary()


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("--offline", action="store_true",
                        help="only the checks that need neither the service nor the "
                             "runtime: what a machine without them (CI) can run")
    parser.add_argument("--native", metavar="CUA",
                        help="also hold the Swift engine against this one: CUA is the built "
                             "program (`swift build --package-path app -c release --product "
                             "cua`, then `--show-bin-path` says where it is). Offline it is "
                             "compared file by file and answer by answer; otherwise it also "
                             "goes through the service, and with --state reads that app")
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
    parser.add_argument("--console", action="store_true",
                        help="also build CUA Console (app/, needs the Swift toolchain) and "
                             "run its edit / refuse / revoke round trip against a scratch "
                             "state directory")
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


def run_optional_checks(session, env, args):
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
    check_policy_followed(session, env, args)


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

def check_layout(env):
    """The skill folder runs as it is: the entry, the engine beside it, nothing built."""
    print("== the skill folder is the program")
    engine = [os.path.join(ENGINE, "server.py")] + [
        os.path.join(ENGINE, "lib", name)
        for name in ("config.py", "guard.py", "repl.py", "bridge.js", "policy.py",
                     "appserver_shim.py")]
    missing = [path for path in engine + [os.path.join(SKILL, "bin", "cua.py")]
               if not os.path.isfile(path)]
    check("the entry and the engine's sources are in the skill folder", not missing, missing)

    def bytecode():
        return sorted(os.path.join(folder, name) for folder, _, names in os.walk(SKILL)
                      for name in names if name.endswith(".pyc"))

    before = bytecode()
    listed = run_cli(env, "--list-tools", timeout=60)
    check("the entry runs the engine", listed.returncode == 0
          and b"get_app_state" in listed.stdout, listed.stdout[-300:])
    # The folder also sits inside a signed app bundle, which must stay as it was built.
    check("running it leaves no bytecode in the folder", bytecode() == before,
          [path for path in bytecode() if path not in before])


def _source():
    """The engine's server.py as a module, for what can be checked without a Mac app."""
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


# -- the Swift engine --------------------------------------------------------

# What a policy file may hold, the refused shapes included.
NATIVE_POLICIES = [
    None, {}, {"mode": "ASK"}, {"mode": "open", "allow": ["TextEdit", "com.apple.Notes"]},
    {"mode": "anything"}, {"mode": "\ufeffopen"}, {"allow": "TextEdit"}, {"deny": None, "screen_deny": ["Mail"]},
    {"screenshots": "TEXT"}, {"screenshots": "video"}, {"screenshots": "\ufefftext"}, {"screenshots_keep": 0},
    {"screenshots_keep": True}, {"screenshots_keep": -1}, {"screenshots_keep": 2.5},
    {"browser": None}, {"browser": []}, {"browser": {"deny": "github.com"}},
    {"browser": {"deny": ""}}, {"browser": {"read": 0}}, {"browser": {"write": False}},
    {"browser": {"deny": {}}}, {"browser": {"deny": None}},
    {"browser": {"read": ["GitHub.com", "https://Example.org/a", "github.com.", ".sub.example", " "],
                 "write": ["*.Internal"], "deny": ["bank.example", ".bank.example"]}},
    {"browser": {"read": ["github.com/x"]}}, {"browser": {"write": ["localhost:3000"]}},
    {"browser": {"deny": ["http://[::1/"]}}, {"browser": {"deny": ["\uff42\uff41\uff4e\uff4b.example"]}},
    {"browser": {"deny": ["*..x.example"]}}, {"browser": {"deny": ["."]}}, {"browser": {"deny": ["..."]}},
    {"browser": {"read": [5]}},
    {"approvals": 5}, {"approvals": None},
    {"approvals": {"timeout": 5, "temporary_minutes": 99999, "persist": False}},
    {"approvals": {"timeout": 5, "temporary_minutes": 99999, "persist": 0}},
    {"approvals": {"persist": "false"}}, {"approvals": {"persist": None}},
    {"approvals": {"timeout": True}}, {"approvals": {"timeout": 30.5}},
    {"approvals": {"temporary_minutes": False}},
    {"approvals": {"timeout": 30, "prompt": "terminal"}},
    {"approvals": {"timeout": "30", "prompt": "terminal"}}, {"approvals": {"timeout": "soon"}},
    {"audit": {"enabled": False, "path": "/tmp/a.jsonl"}}, {"audit": {"path": ""}},
    {"audit": 5}, {"audit": None}, {"audit": []}, {"audit": {"path": 7}},
    {"audit": {"enabled": "false"}}, {"audit": {"enabled": 0}}, {"audit": {"enabled": None}},
]
NATIVE_POLICY_KEYS = ("mode", "allow", "deny", "screen_deny", "screenshots", "screenshots_keep",
                      "browser")
CONSOLE = "com.codex-computer-use.console"
TEXTEDIT = {"bundle_id": "com.apple.TextEdit", "display_name": "TextEdit",
            "app_path": "/System/Applications/TextEdit.app", "risk": None}
PATHLESS = {"bundle_id": "com.example.Tool", "display_name": "Tool", "app_path": None,
            "risk": None}
# (policy file, the app as the service names it, the app as the caller named it)
NATIVE_DECISIONS = [
    ({}, TEXTEDIT, "TextEdit"),
    ({"allow": ["com.apple.textedit"]}, TEXTEDIT, "TextEdit"),
    ({"allow": ["tool"]}, PATHLESS, "com.example.Tool"),
    ({"allow": ["Text Edit"]}, TEXTEDIT, "Text Edit"),
    ({"mode": "open"}, PATHLESS, "Tool"),
    ({"mode": "open", "deny": ["TEXTEDIT"]}, TEXTEDIT, "com.apple.TextEdit"),
    ({"mode": "open", "allow": ["TextEdit"], "deny": ["com.apple.TextEdit"]}, TEXTEDIT, "x"),
    ({"mode": "open", "allow": [CONSOLE]},
     {"bundle_id": CONSOLE, "display_name": "CUA Console", "app_path": "/A/CUA Console.app",
      "risk": None}, "CUA Console"),
    ({"mode": "open"}, {"bundle_id": "", "display_name": "Console", "app_path": None,
                        "risk": None}, CONSOLE.upper()),
    # Follow-up E: scalar equality (no NFC/NFD equivalence), final sigma, U+FEFF / combining / ZWJ.
    ({"allow": ["\u00e9"]}, {"bundle_id": "e\u0301", "display_name": "x", "app_path": None, "risk": None}, "x"),
    ({"allow": ["\u03bf\u03b4\u03bf\u03c2"]},
     {"bundle_id": "\u039f\u0394\u039f\u03a3", "display_name": "x", "app_path": None, "risk": None}, "x"),
    ({"allow": ["\u03bf\u03b4\u03bf\u03c3"]},
     {"bundle_id": "\u039f\u0394\u039f\u03a3", "display_name": "x", "app_path": None, "risk": None}, "x"),
    ({"allow": ["\ufeffTextEdit"]}, TEXTEDIT, "TextEdit"),
    ({"mode": "open", "deny": ["TextEdit\u0301", "\u200dTextEdit", "\u00adTextEdit"]}, TEXTEDIT, "TextEdit"),
]
# What the service asks its `codex app-server`, and a few things it does not.
NATIVE_ASKED = [
    {"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "smoke"}}},
    {"method": "initialized"},
    {"id": 2, "method": "getAuthStatus", "params": {"includeToken": True, "refreshToken": False}},
    {"id": 3, "method": "account/read", "params": {}},
    {"id": "four", "method": "configRequirements/read"},
    {"id": 5, "method": "config/read", "params": {"includeLayers": False}},
    {"id": 6, "method": "thread/start", "params": {}},
    {"id": 7},
]
NATIVE_CONFIG = """model = "gpt-smoke" # a comment
approval_policy = 'never'
model_context_window = 200000
[features]
web_search = true
[projects."/Users/someone/a b"]
trust_level = "trusted"
[mcp_servers.one]
command = "one"
args = ["a", "b"]
"""


def check_native(native):
    """For as long as there are two engines they must agree: on the constants, on the
    files both keep up to date, on what an app may do, and on what a caller reads."""
    print("== the Swift engine agrees with this one (offline)")
    if not check("it is built", os.path.isfile(native) and os.access(native, os.X_OK), native):
        return
    try:
        source = _source()
        from lib import config, dialog, guard, policy, repl
    except Exception as exc:
        check("the engine imports", False, exc)
        return
    work = tempfile.mkdtemp(prefix="cua-native-")
    names = ("CUA_MCP_STATE_DIR", "CUA_MCP_POLICY", "CODEX_HOME", "CUA_SHIM_DIR")
    kept = {name: os.environ.get(name) for name in names}
    # Spelled the awkward way on purpose: neither engine may tidy the path, or the
    # LaunchAgent each writes would differ and each would reload it after the other.
    state = work + "//state/"
    os.environ.update(CUA_MCP_STATE_DIR=state, CUA_MCP_POLICY=os.path.join(work, "policy.json"),
                      CODEX_HOME=os.path.join(work, "codex"))
    os.environ.pop("CUA_SHIM_DIR", None)
    os.makedirs(os.environ["CODEX_HOME"])
    secret = "smoke-secret-%d" % os.getpid()
    with open(os.path.join(work, "codex", "auth.json"), "w", encoding="utf-8") as fh:
        json.dump({"tokens": {"access_token": secret}}, fh)
    with open(os.path.join(work, "codex", "config.toml"), "w", encoding="utf-8") as fh:
        fh.write(NATIVE_CONFIG)

    def run(*argv, sent=None, env=None, program=None):
        # Nothing to send is an empty stdin, never this process's own: a program that
        # reads to the end would wait on whatever that happens to be.
        feed = {"stdin": subprocess.DEVNULL} if sent is None else {"input": sent}
        return subprocess.run(program or [native] + list(argv), timeout=120,
                              capture_output=True, env=env or dict(os.environ), **feed)

    def dumped(name, *sent, env=None):
        """`--debug-dump NAME`, fed the JSON of `sent` when there is one (None included)."""
        said = run("--debug-dump", name, env=env,
                   sent=json.dumps(sent[0]).encode("utf-8") if sent else None)
        try:
            return said.returncode, json.loads(said.stdout.decode("utf-8"))
        except ValueError:
            return said.returncode, None

    try:
        tested = run("--selftest")
        check("its own checks pass", tested.returncode == 0 and b"FAIL" not in tested.stdout,
              [line for line in tested.stdout.decode("utf-8", "replace").split("\n")
               if line.startswith("FAIL")] or tested.stderr[-300:])

        _, said = dumped("constants")
        ours = {"version": config.VERSION, "apiVersion": config.API_VERSION,
                "agentLabel": guard.AGENT_LABEL, "consoleBundleID": config.CONSOLE_BUNDLE_ID,
                "socket": config.socket_path(), "stateDir": config.state_dir(),
                "policyPath": config.policy_path(), "lockPath": dialog.LOCK_PATH,
                "serviceBasePath": guard.SERVICE_BASE_PATH,
                "instructions": source.INSTRUCTIONS}
        check("version, protocol, labels, paths and instructions are the same", said == ours,
              {key: (ours[key], (said or {}).get(key)) for key in ours
               if (said or {}).get(key) != ours[key]})

        with open(os.path.join(ENGINE, "lib", "bridge.js"), "rb") as fh:
            template = fh.read()
        check("it carries this engine's bridge.js, byte for byte",
              _read(os.path.join(ROOT, "app", "Sources", "CUAEngine", "bridge.js")) == template)
        filled = (repl.bridge_source()
                  .replace('"__SOCKET_PATH__"', json.dumps(config.socket_path()))
                  .replace('"__API_VERSION__"', json.dumps(config.API_VERSION)))
        check("and fills it in the same way",
              run("--debug-dump", "bridge").stdout == filled.encode("utf-8"))

        ours = guard.agent_plist_bytes()
        theirs = run("--debug-dump", "agent-plist").stdout
        check("both write the same LaunchAgent, byte for byte", ours == theirs,
              theirs.decode("utf-8", "replace"))
        wrapper = (_read(os.path.join(config.state_dir(), "bin", "codex")) or b"").decode("utf-8")
        check("the codex it puts on the service's PATH is itself",
              wrapper.startswith("#!/bin/bash\n") and wrapper.endswith('/cua "$@"\n')
              and os.access(os.path.join(config.state_dir(), "bin", "codex"), os.X_OK), wrapper)

        shown = [run("--debug-dump", "state-text", sent=sent.encode("utf-8"))
                 .stdout.decode("utf-8") for _, sent, _ in RENDERINGS]
        check("an accessibility tree is rendered the same",
              shown == [expected for _, _, expected in RENDERINGS]
              and shown == [source._one_line_per_node(sent) for _, sent, _ in RENDERINGS],
              [label for (label, _, expected), got in zip(RENDERINGS, shown) if got != expected])

        differing = []
        for stored in NATIVE_POLICIES:
            try:
                ours = config.policy_from(stored)
                ours = dict({key: ours[key] for key in NATIVE_POLICY_KEYS},
                            approvals={key: ours["approvals"][key]
                                       for key in ("persist", "timeout", "temporary_minutes")},
                            audit={"enabled": bool(ours["audit"].get("enabled", True)),
                                   "path": ours["audit"].get("path") or None})
            except SystemExit:
                ours = None
            code, theirs = dumped("policy", stored)
            if (ours is None) != (code != 0) or (ours is not None and ours != theirs):
                differing.append((stored, ours, theirs))
        check("a policy file means the same to both, and both refuse the same ones",
              not differing, differing[:2])

        differing = []
        for stored, target, app in NATIVE_DECISIONS:
            try:
                ours = {"grant": policy.authorize(config.policy_from(stored), target, app)}
            except policy.Denied as exc:
                ours = {"denied": str(exc)}
            _, theirs = dumped("authorize", {"policy": stored, "target": target, "app": app})
            if ours != theirs:
                differing.append((stored, app, ours, theirs))
        check("an app is allowed or refused alike, in the same words", not differing,
              differing[:2])

        ask = {"policy": {"mode": "ask"}, "target": TEXTEDIT, "app": "TextEdit"}
        _, said = dumped("authorize", ask)
        asking, dialog.ask = dialog.ask, lambda subject, timeout=120, minutes=30: dialog.UNAVAILABLE
        try:
            policy.authorize(config.policy_from(ask["policy"]), TEXTEDIT, "TextEdit")
            ours = {"grant": "without asking"}
        except policy.Denied as exc:
            ours = {"denied": str(exc)}
        finally:
            dialog.ask = asking
        check("with no dialog to show, asking is a no in the same words",
              said == ours and "could not show an approval dialog" in ours.get("denied", ""),
              (ours, said))
        approvals = os.path.join(config.state_dir(), "approvals.json")
        with open(approvals, "w", encoding="utf-8") as fh:
            json.dump({TEXTEDIT["bundle_id"]: {"until": int(time.time()) + 600},
                       PATHLESS["bundle_id"]: {"until": int(time.time()) - 600}}, fh)
        granted = dumped("authorize", ask)[1]
        lapsed = dumped("authorize", dict(ask, target=PATHLESS, app="Tool"))[1]
        check("an approval this engine recorded holds there too, until it runs out",
              granted == {"grant": TEXTEDIT["app_path"]} and "denied" in (lapsed or {}),
              (granted, lapsed))
        os.remove(approvals)

        # The approval lock, under a HOME of its own so that the real one is left alone.
        home = os.path.join(work, "home")
        lock = os.path.join(home, "Library", "Caches", "codex-computer-use", "approval.lock")
        os.makedirs(os.path.dirname(lock))
        with open(lock, "w", encoding="utf-8") as fh:
            json.dump({"pid": os.getpid(), "until": time.time() + 60}, fh)
        _, said = dumped("authorize", {"policy": {"mode": "open"}, "target": TEXTEDIT,
                                       "app": "TextEdit"}, env=dict(os.environ, HOME=home))
        check("nothing runs there while this engine has an approval dialog up",
              "An approval dialog is waiting" in (said or {}).get("denied", ""), said)

        sent = ("\n".join(json.dumps(message) for message in NATIVE_ASKED)
                + "\nnot json\n").encode("utf-8")
        answers = []
        for program in ([sys.executable, LAUNCHER], [native]):
            said = run(program=program + ["app-server", "--listen", "stdio://"], sent=sent)
            lines = [json.loads(line) for line in said.stdout.decode("utf-8").split("\n") if line]
            for line in lines:
                line.pop("emittedAtMs", None)
            answers.append((said.returncode, lines, said.stdout))
        check("the app-server stand-in answers the service the same",
              answers[0][:2] == answers[1][:2] and len(answers[1][1]) == 9,
              [pair for pair in zip(answers[0][1], answers[1][1]) if pair[0] != pair[1]][:2]
              or (len(answers[0][1]), len(answers[1][1])))
        check("with no token, no account, and nothing out of auth.json",
              secret.encode("utf-8") not in answers[1][2]
              and any(line.get("result", {}).get("authToken", 0) is None for line in answers[1][1])
              and any(line.get("result", {}).get("account", 0) is None for line in answers[1][1]))
        trace = (_read(os.path.join(config.state_dir(), "appserver-shim.log")) or b"").decode("utf-8")
        words = [line.split(" ")[1:] for line in trace.split("\n") if line]
        check("its trace holds method names and nothing else",
              len(words) == 12 and all(len(entry) == 2 and entry[0].startswith("pid=")
                                       for entry in words)
              and [entry[1] for entry in words[6:]] == [entry[1] for entry in words[:6]], trace)

        refused = [run("--call", "get_app_state", "--json", "[1]"),
                   run("--call", "nope", "--json", "{}")]
        check("a call it cannot make sense of it refuses, and does nothing",
              [said.returncode for said in refused] == [2, 2]
              and b"--json must be a JSON object" in refused[0].stderr
              and b"unknown tool 'nope'" in refused[1].stderr,
              [(said.returncode, said.stderr[-120:]) for said in refused])

        check_native_catalogue(run, source)
        check_native_dialog(dumped, dialog)
        check_native_policy_file(run, config)
        check_native_calls(native, source, config, work)
        check_native_browser(native, run, dumped, source, config, work)
        check_native_stdio(run)
        check_native_daemon(run)
        check_native_manage(native, work)
        check_native_vendor(native, run, dumped, source, work)
    finally:
        for name, value in kept.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        shutil.rmtree(work, ignore_errors=True)


def check_native_catalogue(run, source):
    """The tools an agent is offered: every one, word for word and in the same order."""
    try:
        listed = json.loads(run("--list-tools").stdout.decode("utf-8"))
    except ValueError:
        listed = {}
    ours = [{key: tool[key] for key in ("name", "description", "inputSchema")}
            for tool in source.TOOLS]
    theirs = listed.get("tools") or []
    check("it offers the same tools in the same words (%d of %d)"
          % (len(theirs), len(source.TOOLS)),
          theirs == ours and [tool["name"] for tool in theirs] == EXPECTED_TOOLS
          and listed.get("server") == {"name": "codex-computer-use", "version": source.VERSION},
          [pair for pair in zip(ours, theirs) if pair[0] != pair[1]][:1]
          or (len(ours), len(theirs)))


# What an approval dialog may be about.
NATIVE_SUBJECTS = [
    {"kind": "app", "name": "TextEdit", "id": "com.apple.TextEdit", "path": None,
     "warning": None, "risk": None},
    {"kind": "app", "name": "终端 \"Terminal\"", "id": "com.apple.Terminal",
     "path": "/System/Applications/Utilities/Terminal.app",
     "warning": "This app can run commands.", "risk": "high"},
    {"kind": "read", "host": "github.com"},
    {"kind": "write", "host": "*.example.org"},
]


def check_native_dialog(dumped, dialog):
    """The system dialog's title, buttons and text, in both languages."""
    differing, read = [], dialog._language
    try:
        for language in ("zh", "en"):
            dialog._language = language
            for subject in NATIVE_SUBJECTS:
                for minutes in (1, 30, 60, 90, 1440):
                    ours = {"title": dialog.TEXTS[language]["title"],
                            "buttons": list(dialog.buttons(minutes)),
                            "message": dialog.message(subject, minutes)}
                    _, theirs = dumped("dialog-text", {"subject": subject, "minutes": minutes,
                                                       "language": language})
                    if ours != theirs:
                        differing.append((language, minutes, ours, theirs))
    finally:
        dialog._language = read
    check("an approval dialog reads the same from both, in Chinese and in English",
          not differing, differing[:1])


# (the policy file as it is, the list, the entry, the section the list is under)
NATIVE_ADDITIONS = [
    ('{"deny": [], "note": "mine", "mode": "ask", "allow": ["Notes"],'
     ' "browser": {"deny": ["bank.example"]}}', "allow", "com.apple.TextEdit", None),
    ("{}", "allow", "com.apple.TextEdit", None),
    ('{\n  "allow": ["TextEdit"]\n}\n', "allow", "TEXTEDIT", None),
    ('{"note": "caf\\u00e9 \U0001F600", "allow": [], "screenshots_keep": 5,'
     ' "approvals": {"timeout": 30, "persist": false}}', "allow", "备忘录", None),
    ('{"browser": {"read": ["a.example"], "deny": []}, "mode": "open"}', "read",
     "github.com", "browser"),
    ('{"mode": "ask"}', "write", "github.com", "browser"),
    ('{"browser": {"write": ["GitHub.com"]}}', "write", "github.com", "browser"),
    ('{"allow": ["\\u00e9"]}', "allow", "e\u0301", None),
    ('{"allow": ["\\u039f\\u0394\\u039f\\u03a3"]}', "allow", "\u03bf\u03b4\u03bf\u03c2", None),
    ('{"allow": "Notes"}', "allow", "TextEdit", None),
    ('{"allow": [1]}', "allow", "TextEdit", None),
    ('{"mode": "anything"}', "allow", "TextEdit", None),
    ('{"screenshots": "video"}', "allow", "TextEdit", None),
    ('{"browser": []}', "read", "github.com", "browser"),
    ('{"browser": {"read": "all"}}', "read", "github.com", "browser"),
    ("[]", "allow", "TextEdit", None),
    ("{not json", "allow", "TextEdit", None),
]


def check_native_policy_file(run, config):
    """\"Always allow\" rewrites the user's policy file: both must leave the same file."""
    path, differing = config.policy_path(), []
    for text, name, entry, section in NATIVE_ADDITIONS:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        try:
            config.add_to_policy(name, entry, section)
            ours = (_read(path) or b"").decode("utf-8")
            ours = "" if ours == text else ours  # on the list already: not written again
        except SystemExit:
            ours = None
        said = run("--debug-dump", "policy-text", sent=json.dumps(
            {"text": text, "name": name, "entry": entry, "section": section}).encode("utf-8"))
        theirs = said.stdout.decode("utf-8") if said.returncode == 0 else None
        if ours != theirs:
            differing.append((text, entry, ours, theirs))
    os.remove(path)
    check("an entry added to the policy file leaves the same file, and both refuse the same ones",
          not differing, differing[:1])


def _native_scenarios(source):
    """(what is checked, policy, the service's replies, the calls, a plain keyboard?)"""
    app, policy_request = "TextEdit", "ComputerUseIPCAppPolicyRequest"
    target = {"bundleIdentifier": "com.apple.TextEdit", "displayName": "TextEdit",
              "appPath": "/System/Applications/TextEdit.app", "risk": "low"}

    def state(hosts=(), value="hello"):
        text = ("0 window\n\t1 text area Value: %s\n\nThe focused UI element is "
                "1 text area Value: %s" % (value, value))
        return {"ok": True, "result": {"skyshot": {
            "text": text, "screenshot": {"url": "file:///tmp/x.png"},
            "observedHostnames": list(hosts)}}}

    def call(tool, **arguments):
        return {"tool": tool, "arguments": arguments}

    def decided(word):
        return {"ok": True, "result": {"decision": word, "target": target}}

    def failing(error):
        return {"ok": False, "kind": "service", "error": error}

    done = {"ok": True, "result": None}
    base = {
        policy_request: [decided("allowed")], source.GET_SKYSHOT: [state()],
        source.PERFORM_ACTION: [done],
        source.FRONTMOST_WINDOW: [{"ok": True, "result": {
            "bundleIdentifier": "com.apple.TextEdit", "name": "TextEdit",
            "windowTitle": "doc.txt", "extra": 1}}],
        source.LIST_APPS: [{"ok": True, "result": [
            {"bundleIdentifier": "com.apple.TextEdit", "displayName": "TextEdit",
             "isRunning": True, "useCount": 3}, {"displayName": "Nameless"}, {}]}],
    }

    def replies(**changed):
        return dict(base, **{getattr(source, name, name): held for name, held in changed.items()})

    every = [
        call("get_app_state", app=app), call("get_app_state", app=app, disable_diff=True),
        call("get_app_state", app="  "), call("get_app_state"),
        call("click", app=app, element_index="5"),
        call("click", app=app, element_index=7, click_count=2, mouse_button="right"),
        call("click", app=app, x=10, y=20.5, mouse_button="m", observe=True),
        call("click", app=app), call("click", app=app, x=1, y=2, mouse_button="side"),
        call("click", app=app, x=True, y=2),
        call("type_text", app=app, text="hello world"), call("type_text", app=app, text="a, b!"),
        call("type_text", app=app, text="你好\n世界\r\n\n!"),
        call("type_text", app=app, text="hello", method="paste", observe=True),
        call("type_text", app=app, text="x", method="typewriter"), call("type_text", app=app),
        call("type_text", app=app, text="one\ntwo", method="KEYS", observe=True),
        call("paste", app=app, text="<b>x</b>", format="html"),
        call("paste", app=app, text="hello", observe=True),
        call("paste", app=app, text="nope", observe=True),
        call("paste", app=app, text="x", format="rtf"), call("paste", app=app),
        call("press_key", app=app, key="super+c"), call("press_key", app=app, key=" "),
        call("press_key", app=app),
        call("scroll", app=app, element_index="3", direction="D", pages=2),
        call("scroll", app=app, element_index="3", direction="up"),
        call("scroll", app=app, element_index="3", direction="sideways"),
        call("scroll", app=app, element_index="3", direction="up", pages=0),
        call("scroll", app=app, direction="left", x=5, y=6),
        call("drag", app=app, from_x=1, from_y=2, to_x=3.5, to_y=4),
        call("drag", app=app, from_x=1, from_y=2, to_x=3.5),
        call("drag", app=app, from_x=True, from_y=2, to_x=3, to_y=4),
        call("set_value", app=app, element_index="1", value="hello", observe=True),
        call("set_value", app=app, element_index=1, value="other", observe=True),
        call("set_value", app=app, value="x"),
        call("set_value", app=app, element_index="2", value="hello", observe=True),
        call("select_text", app=app, element_index="1", text="ell", selection="cursor_after",
             prefix="h"),
        call("select_text", app=app, element_index="1", text="ell", suffix="o"),
        call("select_text", app=app, element_index="1", text="x", selection="all"),
        call("perform_secondary_action", app=app, element_index="0", action="Raise"),
        call("perform_secondary_action", app=app, element_index="0"),
        call("frontmost_window"), call("list_apps"), call("nope"),
        {"tool": "click", "arguments": [1]}, {"tool": "click", "arguments": None},
    ]
    unread = failing("TextEdit did not read the clipboard")
    lost = {"ok": False, "kind": "transport",
            "error": "cua connect failed: connect ECONNREFUSED /x/computeruse.sock"}
    return [
        ("every tool, on a plain keyboard", {}, base, every, True),
        ("every tool, under an input method", {}, base, every, False),
        ("an action before any state opens a session first", {},
         replies(PERFORM_ACTION=[failing("noActiveSession (-10011)"), done]),
         [call("click", app=app, element_index="5"), call("press_key", app=app, key="a")], True),
        ("a paste the app did not pick up is typed", {}, replies(PERFORM_ACTION=[unread, done]),
         [call("type_text", app=app, text="a, b!"), call("type_text", app=app, text="c, d!")],
         False),
        ("unless keys cannot produce it, or a paste was asked for", {},
         replies(PERFORM_ACTION=[unread, done]),
         [call("type_text", app=app, text="né"),
          call("type_text", app=app, text="e, f!", method="paste")], False),
        ("an action the service refuses is refused", {},
         replies(PERFORM_ACTION=[failing("element 5 is gone")]),
         [call("click", app=app, element_index="5", observe=True),
          call("type_text", app=app, text="hello")], True),
        ("a state that cannot be read after an action", {},
         replies(GET_SKYSHOT=[failing("boom")]),
         [call("press_key", app=app, key="a", observe=True), call("get_app_state", app=app)],
         True),
        ("a denied site is remembered until another page shows",
         {"browser": {"deny": ["bank.example"]}},
         replies(GET_SKYSHOT=[state(["www.bank.example"]), state(["ok.example"]),
                              state(["\ufeffbank.example", "[\u0301::1]", "ok.example"])]),
         [call("get_app_state", app=app), call("click", app=app, element_index="1"),
          call("get_app_state", app=app), call("click", app=app, element_index="1"),
          call("get_app_state", app=app)], True),
        ("what the service forbids stays forbidden", {},
         replies(**{policy_request: [decided("forbidden"), decided("DENIED"),
                                     {"ok": False, "error": "Ambiguous app identifier"},
                                     {"ok": True, "result": {}}]}),
         [call("get_app_state", app=app)] * 4, True),
        ("a service that went away under an open session is asked again, once", {},
         replies(**{policy_request: [lost, decided("allowed")], "GET_SKYSHOT": [lost, state()]}),
         [call("get_app_state", app=app), call("click", app=app, element_index="1")], True),
        ("and when it stays away the call fails, having asked twice", {},
         replies(**{policy_request: [lost], "LIST_APPS": [lost]}),
         [call("get_app_state", app=app), call("list_apps")], True),
        ("the allow list decides", {"mode": "allowlist", "allow": ["Notes"], "screen_deny": []},
         base, [call("click", app=app, element_index="1"), call("frontmost_window")], True),
        ("an app on screen_deny gets no screenshot",
         {"screenshots": "image", "screen_deny": ["textedit"]}, base,
         [call("get_app_state", app=app)], True),
    ]


class _ListedService(object):
    """Stands where the bridge to the service would: it answers from a list and keeps
    what it was sent. The last reply of a kind is given again for as long as asked."""

    def __init__(self, replies):
        self.replies = {kind: list(held) for kind, held in replies.items()}
        self.sent = []

    def alive(self):
        return True

    def close(self):
        pass

    def request(self, request_type, payload, timeout=120.0):
        self.sent.append({"type": request_type, "payload": payload})
        queued = self.replies.get(request_type) or []
        reply = queued.pop(0) if len(queued) > 1 else (queued[0] if queued else None)
        return reply if isinstance(reply, dict) else {"ok": True, "result": None}


def _answer_blocks(result):
    """A tool's answer with its JSON read, so that the order of keys does not count."""
    blocks = []
    for block in result.get("content") or []:
        text = block.get("text")
        try:
            blocks.append(json.loads(text))
        except (TypeError, ValueError):
            blocks.append(text)
    return {"isError": bool(result.get("isError")), "blocks": blocks}


def _audit_records(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            records = [json.loads(line) for line in fh if line.strip()]
    except OSError:
        return []
    for record in records:
        record.pop("ts", None)
    return records


def check_native_calls(native, source, config, work):
    """Every app tool, run by both engines against the same stand-in for the service:
    what each would have sent, what it answers, and what it writes to the audit log."""
    def prepare(policy, name):
        path = os.path.join(work, "audit-%s.jsonl" % name)
        if os.path.exists(path):
            os.remove(path)
        with open(config.policy_path(), "w", encoding="utf-8") as fh:
            json.dump(dict({"mode": "open", "screenshots": "text", "audit": {"path": path}},
                           **policy), fh)
        return path

    def ours(policy, replies, calls, plain):
        path, listed = prepare(policy, "python"), _ListedService(replies)
        source._ascii_keyboard = lambda: plain
        server = source.ComputerUseServer()
        server.bridge = lambda: listed
        results = [_answer_blocks(server.handle_tool_call(
            {"name": call["tool"], "arguments": call["arguments"]})) for call in calls]
        return listed.sent, results, _audit_records(path)

    def theirs(policy, replies, calls, plain):
        path = prepare(policy, "native")
        done = subprocess.run([native, "--debug-dump", "calls"], capture_output=True, timeout=120,
                              input=json.dumps({"calls": calls, "replies": replies,
                                                "ascii": plain}).encode("utf-8"))
        try:
            said = json.loads(done.stdout.decode("utf-8"))
        except ValueError:
            return done.stderr.decode("utf-8", "replace")[-300:], [], []
        return said["sent"], [_answer_blocks(r) for r in said["results"]], _audit_records(path)

    keyboard = source._ascii_keyboard
    try:
        for label, policy, replies, calls, plain in _native_scenarios(source):
            mine, other = ours(policy, replies, calls, plain), theirs(policy, replies, calls, plain)
            detail = ""
            for part, a, b in zip(("requests", "answers", "audit records"), mine, other):
                if a != b:
                    first = next((pair for pair in zip(a, b) if pair[0] != pair[1]),
                                 (len(a), len(b))) if isinstance(b, list) else b
                    detail = "%s: %s" % (part, json.dumps(first, ensure_ascii=False)[:600])
                    break
            check("tools: %s (%d requests, %d audit records)" % (label, len(mine[0]), len(mine[2])),
                  mine == other, detail)
    finally:
        source._ascii_keyboard = keyboard
        os.remove(config.policy_path())


# -- the Swift engine: the browser ---------------------------------------------
#
# Nothing below reaches a browser. The hosts are a text given in place of what `lsof`
# prints and files in a scratch folder, the plugin is a folder under a scratch home,
# the kernel and the browser client answer from lists, and no dialog is shown.

# (url, expected host) covering steps 1 to 9 of the URL reader, independent of the
# Python interpreter version.
URL_HOST_CASES = [
    # Step 1: stringifying, outer whitespace, non-strings
    ("", ""), (" ", ""), ("\t\r\n", ""), (None, ""), (0, ""), (False, ""), (5, ""), (True, ""),
    (["https://a.example/"], ""), ("  https://padded.example/  ", "padded.example"),
    ("\thttps://tabbed.example/\n", "tabbed.example"),
    ("\u3000https://wide-space.example/\u00a0", "wide-space.example"),
    # Step 2: C0 control, space or DEL anywhere inside -> ""
    ("ht\ttps://split.example/", ""), ("https://li\nne.example/", ""),
    ("https://cr\r.example/", ""), ("https://a.example\t.b.example/", ""),
    ("https://a b.example/", ""), ("https://a.example/path with space", ""),
    ("http://a.example\x00/", ""), ("\x01https://ctrl-lead.example/", ""),
    ("https://del.example/\x7f", ""), ("https://esc.example/?q=\x1b", ""),
    ("https://ctrl.example/?q=\x1fx", ""), ("https://ctrl.example/?q=\x1f", "ctrl.example"),
    # Step 3: http or https (any case) followed by "://"; anything else -> ""
    ("https://github.com/a/b", "github.com"), ("HTTPS://GitHub.COM:443/x?y#z", "github.com"),
    ("http://example.org", "example.org"), ("HtTp://MiXeD.Example/", "mixed.example"),
    ("https:/a.example/", ""), ("https:a.example", ""), ("https:\\\\a.example\\", ""),
    ("https:///a.example/", ""), ("//a.example/x", ""), ("a.example/x", ""),
    ("a.example:80/x", ""), ("about:blank", ""), ("chrome://settings/", ""),
    ("chrome-extension://abc/page.html", ""), ("file:///etc/hosts", ""),
    ("data:text/html,x", ""), ("javascript:alert(1)", ""), ("ftp://a.example/", ""),
    ("ws://a.example/", ""), ("view-source:https://a.example/", ""),
    ("blob:https://a.example/uuid", ""), ("http+x://a.example/", ""), ("1http://a.example/", ""),
    # Step 4: authority ends at the first of /, \, ?, #, or end
    ("https://bank.example\\@x.example/", "bank.example"),
    ("https://EXAMPLE.ORG\\@evil.example/", "example.org"),
    ("https://evil.example\\.example.org/", "evil.example"),
    ("https://a.example#@b.example/", "a.example"),
    ("https://a.example?@b.example/", "a.example"),
    ("https://a.example/@b.example", "a.example"),
    ("https://query.example?x=1", "query.example"),
    ("https://frag.example#top", "frag.example"), ("https://", ""),
    # Step 5: userinfo up to and including the last "@"
    ("http://user:pw@Example.org:8080/path", "example.org"),
    ("https://a.example@b.example/", "b.example"),
    ("https://u1@u2@c.example/", "c.example"),
    ("https://a.example:b@c.example:99/", "c.example"),
    ("https://a.example%2F@b.example/", "b.example"),
    ("http://[::1]:80@c.example/", "c.example"),
    ("http://@/", ""), ("http://user@/", ""),
    # Step 6: host and port split; port empty or 1..5 ASCII digits <= 65535
    ("https://sub.Example.org/", "sub.example.org"), ("http://localhost:3000/", "localhost"),
    ("http://example.org:/", "example.org"), ("http://example.org:0/", "example.org"),
    ("http://example.org:00080/", "example.org"), ("http://example.org:65535/", "example.org"),
    ("http://example.org:000080/", ""), ("http://example.org:65536/", ""),
    ("http://a.example:notaport/", ""), ("http://a.example:80:80/", ""), ("http://:80/", ""),
    ("http://[::1]:8080/", "::1"), ("http://[::1]:/", "::1"), ("http://[::1]:65536/", ""),
    ("http://[::1]extra/", ""), ("http://[::1/", ""), ("http://[::1]]:80/", ""),
    # Step 7: bracketed IPv6 in exact Chromium canonical spelling, returned bare
    ("http://[::1]/", "::1"), ("http://[::]/", "::"), ("http://[fe80::]/", "fe80::"),
    ("http://[2001:db8::1]/", "2001:db8::1"),
    ("http://[2001:db8::1:0:0:1]/", "2001:db8::1:0:0:1"),
    ("http://[2001:db8:0:0:1::1]/", ""),
    ("http://[2001:db8:0:0:1::]/", "2001:db8:0:0:1::"),
    ("http://[2001:db8:0:0:1:0:0:0]/", ""),
    ("http://[2001:db8:0:1:1:1:1:1]/", "2001:db8:0:1:1:1:1:1"),
    ("http://[2001:db8::1:1:1:1:1]/", ""),
    ("http://[::ffff:7f00:1]/", "::ffff:7f00:1"),
    ("http://[::ffff:127.0.0.1]/", ""),
    ("http://[0:0:0:0:0:0:0:1]/", ""), ("http://[::01]/", ""),
    ("http://[2001:0db8::1]/", ""), ("http://[2001:DB8::1]/", ""),
    ("http://[2001:db8::1::1]/", ""), ("http://[FE80::1%En0]/x", ""),
    ("http://[not-ipv6]/", ""), ("http://[]/", ""),
    # Step 8: plain host: ASCII only, no %, no forbidden host chars, lowered, trailing dots stripped
    ("https://example.org.", "example.org"), ("https://bank.example./", "bank.example"),
    ("https://bank.example.../x", "bank.example"), ("https://./", ""), ("https://.../", ""),
    ("https://xn--fsq.example/", "xn--fsq.example"), ("https://bank%2Eexample/", ""),
    ("https://\uff42\uff41\uff4e\uff4b.example/", ""), ("https://\uff21\uff22\uff23.example/", ""),
    ("https://\u4f8b\u3048.\u30c6\u30b9\u30c8/\u30d1\u30b9", ""),
    ("https://\u0130stanbul.example/", ""), ("https://\u039f\u0394\u039f\u03a3.example/", ""),
    ("https://\u039f\u0394\u039f\u03a3", ""), ("https://a\u2100b.example/", ""),
    ("https://\u2102.example/", ""), ("https://a.example\u2028/", ""),
    ("https://example.org/\u30d1\u30b9?q=\u4e2d\u6587#\u951a", "example.org"),
    ("http://a<b.example/", ""), ("http://a>b.example/", ""), ("http://a[b.example/", ""),
    ("http://a]b.example/", ""), ("http://a^b.example/", ""), ("http://a|b.example/", ""),
    # Step 9: IPv4 detection (digits or 0x/0X hex last label) -> 4 decimal octets 0..255, no leading zero
    ("http://127.0.0.1:8080/", "127.0.0.1"), ("http://127.0.0.1./", "127.0.0.1"),
    ("http://0.0.0.0/", "0.0.0.0"), ("http://255.255.255.255/", "255.255.255.255"),
    ("http://2130706433/", ""), ("http://0x7f.1/", ""), ("http://0x7f.0.0.1/", ""),
    ("http://127.0.0.0x1/", ""), ("http://0177.0.0.1/", ""), ("http://127.0.0.01/", ""),
    ("http://127.1/", ""), ("http://1.2.3/", ""), ("http://1.2.3.4.5/", ""),
    ("http://256.0.0.1/", ""), ("http://1.2.3.256/", ""), ("http://0/", ""),
    ("http://0x/", ""), ("http://0X/", ""), ("http://foo.0x/", ""),
    ("http://foo.0Xdead/", ""), ("http://foo.123/", ""), ("http://foo.09/", ""),
    ("http://foo.0x1g/", "foo.0x1g"), ("http://127.0.0.1.nip.io/", "127.0.0.1.nip.io"),
    # Follow-up D & E: literal '*' hosts stay as parsed; U+FEFF and invisible/combining scalars match Python
    ("https://*/", "*"), ("https://*.x.example/", "*.x.example"), ("https://foo*bar.example/", "foo*bar.example"),
    ("\ufeffhttps://a.example/", ""), ("https://a.example/\ufeff", "a.example"),
    ("https://a\ufeffb.example/", ""), ("\u00adhttps://a.example/", ""),
    ("\u200bhttps://a.example/", ""), ("\u200dhttps://a.example/", ""),
    ("https://a.example/\u0301", "a.example"), ("https://a\u0301.example/", ""),
]
NATIVE_URLS = [url for url, _ in URL_HOST_CASES]
# Kept for the stdlib json/base64 checks further down, where CPython changed after 3.9.
PYTHON_39 = sys.version_info < (3, 10)

# (entry, expected normalised pattern or "" when blank or "refused").
HOST_PATTERN_CASES = [
    ("", ""), ("   ", ""), ("\t\r\n", ""), ("\u3000\u00a0", ""),
    ("GitHub.com", "github.com"), ("github.com.", "github.com"),
    (".github.com", "github.com"), ("..GitHub.com.", "github.com"),
    ("  .example.org  ", "example.org"), (".127.0.0.1", "127.0.0.1"),
    ("  Example.ORG...  ", "example.org"), ("*.GitHub.com", "*.github.com"),
    ("*.Example.ORG.", "*.example.org"), ("*", "*"), (" * ", "*"),
    ("localhost", "localhost"), ("xn--fsq.example", "xn--fsq.example"),
    ("127.0.0.1", "127.0.0.1"), ("127.0.0.1.", "127.0.0.1"),
    ("::1", "::1"), ("2001:db8::1", "2001:db8::1"), ("::ffff:7f00:1", "::ffff:7f00:1"),
    ("https://GitHub.com/x", "github.com"),
    ("HTTPS://User:pw@Example.ORG:8443/p?q#f", "example.org"),
    ("https://bank.example./login", "bank.example"),
    ("http://127.0.0.1:8080/a", "127.0.0.1"), ("http://[::1]:80/", "::1"),
    ("https://bank.example\\@x.example/", "bank.example"),
    ("github.com/x", "refused"), ("localhost:3000", "refused"), ("user@github.com", "refused"),
    ("github.com?q=1", "refused"), ("github.com#top", "refused"), ("github.com\\x", "refused"),
    (".", "refused"), ("..", "refused"), ("...", "refused"), (" . ", "refused"), (" ... ", "refused"),
    ("*.", "refused"), ("*..", "refused"), ("*..x.example", "refused"), ("*...", "refused"),
    (".::1", "refused"), (".*.x.example", "refused"),
    ("*.*", "refused"), ("*github.com", "refused"), ("github.*", "refused"),
    ("https://*/", "refused"), ("https://*.github.com/", "refused"),
    ("://", "refused"), ("https://", "refused"), ("ftp://github.com/", "refused"),
    ("chrome://settings/", "refused"), ("http://[::1/", "refused"),
    ("https://x.internal:notaport/", "refused"), ("[::1]", "refused"),
    ("2001:DB8::1", "refused"), ("0:0:0:0:0:0:0:1", "refused"),
    ("::ffff:127.0.0.1", "refused"), ("fe80::1%en0", "refused"),
    ("HTTP://[FE80::1%En0]/", "refused"), ("2130706433", "refused"),
    ("0x7f.1", "refused"), ("0177.0.0.1", "refused"), ("1.2.3.256", "refused"),
    ("bank%2Eexample", "refused"), ("https://bank%2Eexample/", "refused"),
    ("\uff42\uff41\uff4e\uff4b.example", "refused"), ("\u039f\u0394\u039f\u03a3", "refused"),
    ("https://\u039f\u0394\u039f\u03a3.Example/", "refused"),
    ("\ufeffgithub.com", "refused"), ("\ufeff*.github.com", "refused"),
    ("\ufeffhttps://github.com/", "refused"), ("\ufeff", "refused"),
    ("github.com\ufeff", "refused"), ("*.\u0301github.com", "refused"),
    ("*.\u200dgithub.com", "refused"),
    ("a b.example", "refused"), ("https://A B.example/x", "refused"),
    ("a\tb.example", "refused"), (None, "refused"), (5, "refused"), (True, "refused"),
    (["github.com"], "refused"),
]

# (the policy file, sites asked about); every site is asked about to read and to write.
NATIVE_SITES = [
    "https://github.com/a", "https://Gist.GitHub.com/x", "https://notgithub.com/",
    "http://example.org:8080/", "https://ads.example.org/", "https://x.internal/", "https://internal/", "https://bank.example/login",
    "https://login.bank.example/", "https://bank.example\\@x.example/", "https://bank.example./x",
    "https://BANK.example:443/", "https://bank%2Eexample/", "https://\uff42\uff41\uff4e\uff4b.example/",
    "http://2130706433/", "http://0x7f.1/", "http://0177.0.0.1/", "http://127.0.0.1:8080/",
    "about:blank", "chrome://settings/", "https://approved.example/",
    "https://sub.approved.example/", "https://readonly.example/", "https://expired.example/", "", None,
    "http://[::1]:8080/", "http://[0:0:0:0:0:0:0:1]/", "http://[FE80::1%en0]/",
    "https://\u039f\u0394\u039f\u03a3/", "https://\u039f\u0394\u039f\u03a3.example/", "https://a b.example/",
    "https://*/", "https://*.x.example/", "https://*.bank.example/", "https://foo*bar.example/",
]
NATIVE_BROWSER_POLICIES = [
    {},
    {"browser": {"read": ["github.com"], "write": ["example.org", "*.internal"],
                 "deny": ["bank.example", "Ads.Example.org"]}},
    {"mode": "allowlist", "browser": {"write": ["x.example"]}},
    {"mode": "open", "browser": {"deny": ["bank.example"]}},
    {"mode": "open", "browser": {"deny": ["*"]}},
    {"mode": "ask", "browser": {"read": ["github.com"], "deny": ["bank.example"]}},
    {"mode": "open", "deny": ["Browser"]},
    {"browser": {"read": ["*"], "deny": ["bank.example"]}},
    {"browser": {"write": ["*.example.org"]}, "approvals": {"persist": False}},
    # Patterns written as urls, with trailing dots, and in capitals: read as a tab's url is.
    {"browser": {"read": ["http://[::1]:80/", "127.0.0.1.", "  "],
                 "write": ["HTTPS://User:pw@GitHub.COM:8443/p", " *.Internal. "],
                 "deny": ["https://Bank.example./login", " Ads.Example.org... ", "::ffff:7f00:1"]}},
]


def check_native_browser(native, run, dumped, source, config, work):
    """The browser tools: the same JavaScript in the kernel, the same hosts found, the
    same sites allowed, the same calls to the extension host, the same answers."""
    from lib import browser, dialog, policy
    helpers = browser.HostClient.HELPERS.encode("utf-8")
    check("it carries this engine's browser helpers, byte for byte",
          _read(os.path.join(ROOT, "app", "Sources", "CUAEngine", "browser-host.js")) == helpers
          and run("--debug-dump", "browser-helpers").stdout == helpers)
    expected_hosts = [expected for _, expected in URL_HOST_CASES]
    _, hosts = dumped("url-hosts", NATIVE_URLS)
    ours = [policy.url_host(url) for url in NATIVE_URLS]
    check("a url means the site Chromium would load, to both (%d urls)" % len(URL_HOST_CASES),
          ours == expected_hosts and hosts == expected_hosts,
          [(url, want, got_py, got_sw)
           for (url, want), got_py, got_sw in zip(URL_HOST_CASES, ours, hosts or [])
           if got_py != want or got_sw != want][:3] or (len(ours), len(hosts or [])))
    raw_entries = [entry for entry, _ in HOST_PATTERN_CASES]
    expected_patterns = [expected for _, expected in HOST_PATTERN_CASES]
    ours_patterns = ["refused" if p is None else p
                     for p in (config._host_pattern(entry) for entry in raw_entries)]
    _, dumped_patterns = dumped("host-patterns", raw_entries)
    theirs_patterns = ["refused" if p is None else p for p in (dumped_patterns or [])]
    check("a browser list entry normalises or is refused alike (%d entries)"
          % len(HOST_PATTERN_CASES),
          ours_patterns == expected_patterns and theirs_patterns == expected_patterns,
          [(entry, want, got_py, got_sw)
           for (entry, want), got_py, got_sw in zip(HOST_PATTERN_CASES, ours_patterns, theirs_patterns)
           if got_py != want or got_sw != want][:3])
    asking, dialog.ask = dialog.ask, lambda subject, timeout=120, minutes=30: dialog.UNAVAILABLE
    try:
        check_native_browser_policy(dumped, config, policy, work)
        check_native_browser_discovery(dumped, browser, work)
        check_native_browser_client(dumped, browser, work)
        check_native_browser_calls(native, source, config, browser, work)
    finally:
        dialog.ask = asking
    check_native_browser_ways_in(native, run, config, work)


def check_native_browser_policy(dumped, config, policy, work):
    """Which sites may be read and which driven: asked of both, site by site."""
    now = int(time.time())
    with open(config.approvals_path(), "w", encoding="utf-8") as fh:
        json.dump({"browser:write:approved.example": {"until": now + 600},
                   "browser:read:readonly.example": {"until": now + 600},
                   "browser:write:expired.example": {"until": now - 600},
                   "browser:read:": {"until": now + 600}}, fh)
    cases = [{"level": level, "url": url} for url in NATIVE_SITES for level in ("read", "write")]
    tabs = [{"id": number, "url": url, "title": "tab %d" % number}
            for number, url in enumerate(NATIVE_SITES, 1)] + [{"id": 99}]
    differing, records = [], 0
    for number, stored in enumerate(NATIVE_BROWSER_POLICIES):
        paths = [os.path.join(work, "audit-sites-%s-%d.jsonl" % (who, number))
                 for who in ("python", "native")]
        held = config.policy_from(dict(stored, audit={"path": paths[0]}))
        ours = {"enabled": policy.browser_enabled(held), "cases": []}
        for case in cases:
            host = policy.url_host(case["url"])
            decided = {"host": host, "allowed": policy.browser_allowed(held, case["level"], host)}
            try:
                decided["outcome"] = {"host": policy.authorize_browser(held, case["level"], case["url"])}
            except policy.Denied as exc:
                decided["outcome"] = {"denied": str(exc)}
            ours["cases"].append(decided)
        ours["shown"], ours["hidden"] = policy.readable_tabs(held, tabs)
        _, theirs = dumped("browser-policy", {"policy": dict(stored, audit={"path": paths[1]}),
                                              "cases": cases, "tabs": tabs})
        noted = [_audit_records(path) for path in paths]
        records += len(noted[0])
        if ours != theirs or noted[0] != noted[1]:
            wrong = [pair for pair in zip(ours["cases"], (theirs or {}).get("cases") or [])
                     if pair[0] != pair[1]][:1]
            differing.append((stored, wrong or [pair for pair in zip(*noted) if pair[0] != pair[1]][:1]
                              or (ours["hidden"], (theirs or {}).get("hidden"))))
    os.remove(config.approvals_path())
    check("a site may be read or driven alike, refused in the same words (%d policies, %d questions, "
          "%d audit records)" % (len(NATIVE_BROWSER_POLICIES), len(cases), records),
          not differing, differing[:1])

    # Explicit security assertions: backslash authority and trailing/uppercase host do not bypass lists.
    allow_x = {"mode": "allowlist", "browser": {"write": ["x.example"]}}
    held_x = config.policy_from(allow_x)
    try:
        policy.authorize_browser(held_x, "write", "https://bank.example\\@x.example/")
        py_bypass = None
    except policy.Denied as exc:
        py_bypass = str(exc)
    _, sw_bypass = dumped("browser-policy", {
        "policy": allow_x,
        "cases": [{"level": "write", "url": "https://bank.example\\@x.example/"}],
        "tabs": []})
    sw_case = ((sw_bypass or {}).get("cases") or [{}])[0]
    check("allowlist write x.example refuses https://bank.example\\@x.example/ on both engines",
          py_bypass is not None and "bank.example is not on the browser write list" in py_bypass
          and sw_case.get("host") == "bank.example" and sw_case.get("allowed") is None
          and sw_case.get("outcome") == {"denied": py_bypass}, (py_bypass, sw_case))

    deny_bank = {"mode": "open", "browser": {"deny": ["bank.example"]}}
    held_deny = config.policy_from(deny_bank)
    deny_urls = ["https://bank.example./x", "https://BANK.example:443/",
                 "https://bank.example\\@x.example/"]
    py_denials = []
    for target_url in deny_urls:
        try:
            policy.authorize_browser(held_deny, "write", target_url)
            py_denials.append(None)
        except policy.Denied as exc:
            py_denials.append(str(exc))
    _, sw_deny = dumped("browser-policy", {
        "policy": deny_bank,
        "cases": [{"level": "write", "url": u} for u in deny_urls],
        "tabs": []})
    sw_deny_cases = (sw_deny or {}).get("cases") or []
    check("deny bank.example denies trailing-dot, uppercase-with-port and backslash-@ URLs on both",
          all(d and "bank.example is on the browser deny list" in d for d in py_denials)
          and len(sw_deny_cases) == len(deny_urls)
          and all(c.get("host") == "bank.example" and c.get("allowed") is False
                  and c.get("outcome") == {"denied": d}
                  for c, d in zip(sw_deny_cases, py_denials)),
          (py_denials, sw_deny_cases))

    # Follow-up F: leading dot in deny list matches host and subdomains (no fail-open).
    dot_deny = {"mode": "open", "browser": {"deny": [".bank.example"]}}
    held_dot = config.policy_from(dot_deny)
    dot_urls = ["https://bank.example/", "https://login.bank.example/"]
    _, sw_dot = dumped("browser-policy", {
        "policy": dot_deny,
        "cases": [{"level": "read", "url": u} for u in dot_urls],
        "tabs": [{"id": 1, "url": "https://bank.example/"}, {"id": 2, "url": "https://ok.example/"}]})
    check("a deny entry with a leading dot strips the dot and denies both apex and subdomain",
          held_dot["browser"]["deny"] == ["bank.example"]
          and all(policy.browser_allowed(held_dot, "read", policy.url_host(u)) is False for u in dot_urls)
          and all(c.get("allowed") is False and "bank.example is on the browser deny list"
                  in (c.get("outcome") or {}).get("denied", "")
                  for c in (sw_dot or {}).get("cases") or [])
          and len((sw_dot or {}).get("shown") or []) == 1 and (sw_dot or {}).get("hidden") == 1,
          (held_dot["browser"], sw_dot))

    # Follow-up D: wildcard hosts ('*', '*.x.example') are never allowed, asked, or listed.
    star_msg = "Browser access is not allowed: a page whose host contains '*' cannot be approved or driven."
    star_urls = ["https://*/", "https://*.x.example/", "https://foo*bar.example/"]
    star_tabs = [{"id": 1, "url": "https://*/"}, {"id": 2, "url": "https://*.x.example/"},
                 {"id": 3, "url": "https://ok.example/"}]
    with open(config.approvals_path(), "w", encoding="utf-8") as fh:
        json.dump({"browser:write:*": {"until": now + 600},
                   "browser:write:*.x.example": {"until": now + 600}}, fh)
    try:
        star_ok = True
        star_detail = None
        for pol in ({"mode": "open"},
                    {"mode": "allowlist", "browser": {"read": ["*"], "write": ["*", "*.x.example"]}},
                    {"mode": "ask", "browser": {"deny": ["bank.example"]}}):
            held_star = config.policy_from(pol)
            _, sw_star = dumped("browser-policy", {
                "policy": pol,
                "cases": [{"level": lvl, "url": u} for u in star_urls for lvl in ("read", "write")],
                "tabs": star_tabs})
            for case, (u, lvl) in zip((sw_star or {}).get("cases") or [],
                                      [(u, lvl) for u in star_urls for lvl in ("read", "write")]):
                try:
                    policy.authorize_browser(held_star, lvl, u)
                    py_err = None
                except policy.Denied as exc:
                    py_err = str(exc)
                if py_err != star_msg or case.get("allowed") is not None or case.get("outcome") != {"denied": star_msg}:
                    star_ok, star_detail = False, (pol, u, lvl, py_err, case)
                    break
            py_shown, py_hidden = policy.readable_tabs(held_star, star_tabs)
            if any("*" in policy.url_host(t["url"]) for t in py_shown + ((sw_star or {}).get("shown") or [])):
                star_ok, star_detail = False, (pol, py_shown, sw_star)
        # Deny check still comes BEFORE wildcard refusal.
        deny_star_pol = {"mode": "open", "browser": {"deny": ["x.example"]}}
        _, sw_deny_star = dumped("browser-policy", {
            "policy": deny_star_pol,
            "cases": [{"level": "read", "url": "https://*.x.example/"}], "tabs": []})
        deny_star_case = ((sw_deny_star or {}).get("cases") or [{}])[0]
        check("hosts containing '*' are refused in every mode and omitted from readable_tabs, after deny",
              star_ok and deny_star_case.get("allowed") is False
              and "*.x.example is on the browser deny list"
              in (deny_star_case.get("outcome") or {}).get("denied", ""),
              star_detail or deny_star_case)
    finally:
        if os.path.exists(config.approvals_path()):
            os.remove(config.approvals_path())


def _lsof(directory, holders, noise=True):
    """What `lsof -nP -U -Fpcn` prints for (pid, command, socket names) holders."""
    lines = ["p1", "claunchd", "n/private/var/run/syslog", "n->0x1b2c3d4e5f"] if noise else []
    for pid, command, names in holders:
        lines += ["p%s" % pid, "c%s" % command]
        lines += ["n%s" % os.path.join(directory, name) for name in names] + ["n->0xabc"]
    return "\n".join(lines) + "\n"


def _browser_home(work, name, registry=None, hosts=()):
    """A home folder with a plugin registry and plugin folders in it. `hosts` are
    paths under the plugin cache to put a host binary at."""
    home = os.path.join(work, "homes", name)
    os.makedirs(home)
    for host in hosts:
        path = os.path.join(home, ".codex", "plugins", "cache", host)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write("#!/bin/sh\n")
    if registry is not None:
        folder = os.path.join(home, "Library", "Application Support", "OpenAI", "Codex")
        os.makedirs(folder)
        with open(os.path.join(folder, "chrome-native-hosts-v2.json"), "w", encoding="utf-8") as fh:
            fh.write(registry if isinstance(registry, str) else json.dumps(registry))
    return home


class _BrowserFixture(object):
    """Points this engine's browser module at a scratch home and at a text in place of
    what `lsof` prints, for as long as it is entered."""

    def __init__(self, browser, home, printed, directory):
        self.browser, self.home, self.directory = browser, home, directory
        self.printed = list(printed) if isinstance(printed, list) else [printed]

    def _run(self, *_argv, **_options):
        import types
        text = self.printed.pop(0) if len(self.printed) > 1 else self.printed[0]
        if text is None:
            raise OSError("lsof could not be run")
        return types.SimpleNamespace(stdout=text)

    def __enter__(self):
        import types
        browser = self.browser
        self.kept = (browser.REGISTRY, browser.PLUGIN_GLOB, browser.subprocess, browser.host_sockets,
                     browser.connected_browsers, os.environ.get("HOME"))
        browser.REGISTRY = os.path.join(self.home, "Library", "Application Support", "OpenAI",
                                        "Codex", "chrome-native-hosts-v2.json")
        browser.PLUGIN_GLOB = os.path.join(self.home, ".codex", "plugins", "cache", "*", "chrome", "*",
                                           "extension-host", "macos", "*", "*")
        browser.subprocess = types.SimpleNamespace(run=self._run)
        sockets, browsers = browser.host_sockets, browser.connected_browsers
        browser.host_sockets = lambda directory=self.directory: sockets(directory)
        browser.connected_browsers = lambda directory=self.directory: browsers(directory)
        os.environ["HOME"] = self.home
        return self

    def __exit__(self, *_exc):
        browser = self.browser
        (browser.REGISTRY, browser.PLUGIN_GLOB, browser.subprocess, browser.host_sockets,
         browser.connected_browsers, home) = self.kept
        if home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = home


def check_native_browser_discovery(dumped, browser, work):
    """Where the plugin is and which extension hosts are running, read from the same
    folders and the same listing of sockets by both. Nothing real is listed."""
    arch = os.path.join("extension-host", "macos", "arm64", "ChatGPT for Chrome")
    homes = [
        ("no plugin at all", _browser_home(work, "none")),
        ("a registry that names no file", _browser_home(work, "stale", {"entries": [
            {"updatedAt": "2026-01-01", "paths": {"extensionHostPath": "/nonexistent/host"}}]})),
        ("only the cache", _browser_home(work, "cache", "{ not json", [
            os.path.join("openai", "chrome", "26.0901", arch),
            os.path.join("openai", "chrome", "26.1120", arch),
            os.path.join("another", "chrome", "9.9", arch), os.path.join(".hidden", "chrome", "99.0", arch),
            os.path.join("openai", "chrome", "26.1120", "extension-host", "macos", "arm64", ".hidden"),
            os.path.join("zz", "chrome", "1.0", "extension-host", "linux", "arm64", "host"),
            os.path.join("zzz", "notchrome", "1.0", arch)])),
    ]
    listed = _browser_home(work, "registry", None, [
        os.path.join("openai", "chrome", "26.1120", arch), os.path.join("openai", "chrome", "25.0101", arch),
        os.path.join("openai", "chrome", "24.0101", arch)])
    cache = os.path.join(listed, ".codex", "plugins", "cache", "openai", "chrome")
    os.symlink(os.path.join(cache, "24.0101"), os.path.join(listed, "linked"))
    os.makedirs(os.path.join(cache, "27.0000", "extension-host", "macos", "arm64", "a folder"))
    registry = {"entries": [
        "not an entry", {"updatedAt": "2026-03-01", "paths": {"extensionHostPath": ""}},
        {"updatedAt": "2026-05-01", "paths": {"extensionHostPath": os.path.join(cache, "gone", arch)}},
        {"updatedAt": "2026-04-01", "paths": {
            "extensionHostPath": os.path.join(listed, "linked", ".", "extension-host", "macos", "..",
                                              "macos", "arm64", "ChatGPT for Chrome")}},
        {"updatedAt": "2026-04-01", "paths": {"extensionHostPath": os.path.join(cache, "25.0101", arch)}},
        {"paths": {"extensionHostPath": os.path.join(cache, "26.1120", arch)}},
        {"updatedAt": "2026-06-01"}, {"updatedAt": "2026-07-01", "paths": None}]}
    folder = os.path.join(listed, "Library", "Application Support", "OpenAI", "Codex")
    os.makedirs(folder)
    with open(os.path.join(folder, "chrome-native-hosts-v2.json"), "w", encoding="utf-8") as fh:
        json.dump(registry, fh)
    homes.append(("the registry's newest entry that is there, through a link", listed))
    tilde = _browser_home(work, "tilde", None, [os.path.join("openai", "chrome", "3.2.1", arch)])
    with open(os.path.join(tilde, "host"), "w") as fh:
        fh.write("#!/bin/sh\n")
    os.makedirs(os.path.join(tilde, "Library", "Application Support", "OpenAI", "Codex"))
    with open(os.path.join(tilde, "Library", "Application Support", "OpenAI", "Codex",
                           "chrome-native-hosts-v2.json"), "w", encoding="utf-8") as fh:
        json.dump({"entries": [{"paths": {"extensionHostPath": "~/host"}}]}, fh)
    homes.append(("a path under ~", tilde))

    # Sockets: two held by a host, one by something else, one by nobody, and two of the
    # same moment. The pids are a child of this process and this process itself, so
    # that the browser behind a host is whatever started them.
    sockets = os.path.join(work, "sockets")
    os.makedirs(sockets)
    for age, name in enumerate(("old.sock", "new.sock", "other.sock", "stale.sock", "twin-a.sock",
                                "twin-b.sock", "notes.txt")):
        path = os.path.join(sockets, name)
        with open(path, "w"):
            pass
        moment = 1700000000 + (50 if name.startswith("twin") else age)
        os.utime(path, (moment, moment))
    child = subprocess.Popen(["/bin/sleep", "30"], stdin=subprocess.DEVNULL)
    try:
        printed = _lsof(sockets, [
            (child.pid, "ChatGPT for Chrome", ["old.sock", "twin-a.sock"]),
            (os.getpid(), "codex-chrome-native-HOST", ["new.sock", "twin-b.sock", "notes.txt"]),
            (2, "node", ["other.sock"]), ("x", "Extension-Host helper", ["missing.sock"])])
        differing = []
        for label, home in homes:
            for directory, text in ((sockets, printed), (sockets + "/", printed),
                                    (os.path.join(work, "nowhere"), printed), (sockets, "")):
                with _BrowserFixture(browser, home, text, directory):
                    plugin = browser.plugin_paths()
                    behind = browser.connected_browsers() if plugin else []
                    ours = {
                        "plugin": plugin,
                        "holders": {path: list(held) for path, held
                                    in browser._socket_holders(directory).items()},
                        "sockets": browser.host_sockets(), "browsers": browser.connected_browsers(),
                        "report": {"browserPlugin": plugin["source"] if plugin else "(not installed)",
                                   "browserPluginVersion": plugin["version"] if plugin else None,
                                   "browserHosts": len(behind),
                                   "browserApps": sorted(set(name for name in behind if name))}}
                _, theirs = dumped("browser-discovery", {"lsof": text, "directory": directory},
                                   env=dict(os.environ, HOME=home))
                if ours != theirs:
                    differing.append((label, directory, ours, theirs))
        with _BrowserFixture(browser, listed, printed, sockets):
            found, running = browser.plugin_paths(), browser.host_sockets()
            behind = browser.connected_browsers()
    finally:
        child.kill()
        child.wait()
    order = [os.path.basename(path) for path in running]
    check("the plugin and the running extension hosts are found alike (%d homes)" % len(homes),
          not differing, differing[:1])
    check("by the rules: the registry's newest usable entry, hosts by who holds the socket, newest first",
          found is not None and found["version"] == "24.0101"
          and found["source"] == os.path.realpath(os.path.join(cache, "24.0101"))
          and sorted(order[:2]) == ["twin-a.sock", "twin-b.sock"] and order[2:] == ["new.sock", "old.sock"],
          (found, order))
    check("the browser behind a host is the app that started it, or nobody's",
          len(behind) == 4 and all(name is None or isinstance(name, str) for name in behind), behind)
    # Follow-up E: is_host substring matching on scalars agrees on combining mark and ZWJ.
    uni_sockets = os.path.join(work, "uni-sockets")
    os.makedirs(uni_sockets)
    for name in ("comb.sock", "zwj.sock", "chrome-comb.sock"):
        with open(os.path.join(uni_sockets, name), "w"):
            pass
    uni_lsof = _lsof(uni_sockets, [
        (os.getpid(), "extension-host\u0301", ["comb.sock"]),
        (os.getpid(), "extension-host\u200d", ["zwj.sock"]),
        (os.getpid(), "ChatGPT for Chrome\u0301", ["chrome-comb.sock"])])
    with _BrowserFixture(browser, listed, uni_lsof, uni_sockets):
        uni_py = sorted(browser.host_sockets())
    _, uni_sw = dumped("browser-discovery", {"lsof": uni_lsof, "directory": uni_sockets},
                       env=dict(os.environ, HOME=listed))
    check("extension host name matching agrees on combining marks and ZWJ",
          uni_py == sorted((uni_sw or {}).get("sockets") or []) and len(uni_py) == 3,
          (uni_py, uni_sw))


class _ListedHost(object):
    """Stands where an extension host would for this engine's HostClient: every kernel
    it starts answers from the same lists and notes what it was asked to run. The same
    lists go to the Swift engine's `--debug-dump browser-client`."""

    def __init__(self, browser, script):
        from lib.repl import ReplError
        self.browser, self.failure = browser, ReplError
        self.queues = {"call " + method: list(held)
                       for method, held in (script.get("replies") or {}).items()}
        self.queues["helpers"] = list(script.get("helpers") or ["helpers-ready"])
        self.queues["open"] = list(script["open"]) if "open" in script else [
            {"path": "listed", "info": {"type": "extension", "name": "Listed"}}]
        self.evals, self.slept, self.log, self.closed = [], [], [], []
        self.kernels, self.ids, self.clock, self.current = 0, 0, 0.0, None

    def next(self, name, otherwise=None):
        queue = self.queues.get(name) or []
        if not queue:
            return otherwise
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def start(self):
        self.kernels += 1
        self.current = _ListedKernel(self, self.kernels)
        return self.current

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.clock += seconds

    def identifier(self):
        self.ids += 1
        return self.ids

    def __enter__(self):
        import types
        browser = self.browser
        self.kept = (browser.NodeRepl, browser.time, browser.uuid)
        browser.NodeRepl = lambda log=None: types.SimpleNamespace(start=self.start)
        browser.time = types.SimpleNamespace(sleep=self.sleep, time=lambda: self.clock)
        browser.uuid = types.SimpleNamespace(uuid4=self.identifier)
        return self

    def __exit__(self, *_exc):
        self.browser.NodeRepl, self.browser.time, self.browser.uuid = self.kept

    def run(self, steps):
        client = self.browser.HostClient(log=self.log.append)
        results = []
        for step in steps:
            op = step.get("op")
            try:
                if op == "info":
                    value = client.info()
                elif op == "tabs":
                    value = client.tabs()
                elif op == "held_tabs":
                    value = client.held_tabs()
                elif op == "tab_context":
                    value = client.tab_context(step.get("tab"), step.get("url"))
                elif op == "claim_tab":
                    value = client.claim_tab(step.get("tab"))
                elif op == "release":
                    value = client.release()
                elif op == "navigate":
                    value = client.navigate(step.get("tab"), step.get("url"))
                elif op == "click":
                    value = client.click(step.get("tab"), step.get("selector"), step.get("host"))
                elif op == "close":
                    value = client.close()
                elif op == "kill":
                    self.current.dead, value = True, None
                else:
                    raise AssertionError("no such step")
                results.append({"value": value})
            except self.browser.BrowserError as exc:
                results.append({"error": str(exc), "browser": True})
            except Exception as exc:
                results.append({"error": str(exc), "browser": False})
        return {"results": results, "evals": self.evals, "slept": self.slept, "log": self.log,
                "kernels": self.kernels, "closed": self.closed}


class _ListedKernel(object):
    def __init__(self, host, number):
        self.host, self.number, self.dead = host, number, False

    def alive(self):
        return not self.dead

    def close(self):
        self.host.closed.append(self.number)

    def eval(self, code, timeout=60.0, title="js"):
        host, call = self.host, '__cuaHostCall("'
        helpers = code == host.browser.HostClient.HELPERS
        host.evals.append({"kernel": self.number, "code": "<helpers>" if helpers else code,
                           "timeout": timeout, "title": title})
        answer = None
        if helpers:
            answer = host.next("helpers")
        elif title == "browser session":
            answer = ""
        elif "__cuaHostOpen(" in code:
            answer = host.next("open")
        elif call in code:
            answer = host.next("call " + code.split(call, 1)[1].split('"', 1)[0], {"result": None})
        if isinstance(answer, dict) and list(answer) == ["raise"] and isinstance(answer["raise"], str):
            raise host.failure(answer["raise"])
        return answer if isinstance(answer, str) else json.dumps(answer)


def _native_client_scenarios():
    """(what is checked, the lists the host answers from, the client's calls)"""
    def page(**held):
        return {"result": {"result": {"value": json.dumps(held)}}}

    def failing(message):
        return {"error": {"message": message}}

    def step(op, **named):
        return dict(named, op=op)

    done, text = {"result": {}}, {"title": "T", "url": "https://a.example/x", "text": "hello"}
    long_text = "é" * 39990 + "😀" * 20
    reading = {"claimUserTab": [done], "attach": [done], "detach": [done], "turnEnded": [done]}
    return [
        ("tabs are listed without a claim, over one connection",
         {"replies": {"getUserTabs": [{"result": [{"id": 1, "url": "https://a.example/", "title": "A"},
                                                  "junk", {"id": 2}]}, {"result": {"not": "a list"}},
                                      {"result": None}]}},
         [step("tabs"), step("info"), step("tabs"), step("tabs"), step("held_tabs")]),
        ("a page is read in a session of its own, which is ended",
         {"replies": dict(reading, executeCdp=[
             page(**text), page(title="Long", url="", text=long_text + "tail"),
             page(title=None, text=long_text), {"result": {"result": {"value": "not json"}}},
             {"result": {"result": {"value": "[1]"}}}, page(title="No text", url="https://a.example/"),
             page(text=5), {"result": None}, {"result": {"result": {}}}])},
         [step("tab_context", tab="12", url="https://a.example/"),
          step("tab_context", tab=13, url="https://b.example/"), step("tab_context", tab=13)]
         + [step("tab_context", tab=14, url="https://c.example/")] * 6 + [step("held_tabs")]),
        ("notes the kernel writes before its answer are passed over",
         {"replies": {"getUserTabs": [
             "Warning: `x` was declared with const\n  {\"result\": [{\"id\": 3}]}\ntrailing words",
             "{ not json\n[1, \"a\"]", "no json at all", "", "{\"error\": \"plain words\"}",
             "{\"error\": {\"code\": 1}}", "note\n\t{\"result\": [{\"id\": 4}]} and more {",
             "  \"a string\"\n7\nnull"]}},
         [step("tabs")] * 8),
        ("a host that flaps is found again",
         {"replies": {"getUserTabs": [failing("not connected to an extension host"),
                                      failing("Timed out waiting for getUserTabs"),
                                      {"result": [{"id": 5}]}, failing("the host closed the connection"),
                                      failing("socket closed before response"),
                                      failing("NOT CONNECTED TO AN EXTENSION HOST"),
                                      failing("timed out waiting for getUserTabs"),
                                      failing("not connected to an extension host")]}},
         [step("tabs"), step("tabs"), step("tabs")]),
        ("a refusal that is not about the connection is not tried again",
         {"replies": dict(reading, claimUserTab=[failing("No tab with id: 99"), done],
                          executeCdp=[failing("Cannot find context"), page(**text)])},
         [step("tab_context", tab=99), step("tab_context", tab=98), step("tab_context", tab=97)]),
        ("a tab an earlier session still holds is said to be, and our own claim is known",
         {"replies": dict(reading, executeCdp=[page(**text)], claimUserTab=[
             failing("Tab 5 is already part of browser session cua-1"),
             failing("Tab 5 is already part of browser session cua-99"),
             failing("Tab 5 is already part of browser session")])},
         [step("tab_context", tab=5), step("tab_context", tab=5), step("claim_tab", tab=5),
          step("held_tabs"), step("close")]),
        ("a tab is held from claim to release",
         {"replies": dict(reading, executeCdp=[
             page(**text), {"result": {"frameId": "f"}}, page(state="complete", title="N",
                                                              url="https://n.example/"),
             page(found=True, tag="A", text="go", id=1)])},
         [step("claim_tab", tab=7), step("held_tabs"), step("tab_context", tab="7"),
          step("claim_tab", tab=7), step("claim_tab", tab=" 8 "), step("navigate", tab=7,
                                                                       url=" https://n.example/ "),
          step("click", tab=8, selector="#go", host="n.example"), step("release"), step("release"),
          step("held_tabs"), step("tab_context", tab=7)]),
        ("a click is tried once, and says what the page said",
         {"replies": dict(reading, executeCdp=[
             failing("timed out waiting for executeCdp"), page(found=False),
             page(found=False, error="the page moved to another site before the click"),
             page(found=True, tag="BUTTON", text="x" * 120)])},
         [step("click", tab=1, selector="#a"), step("click", tab=1, selector="a[title=\"q'\"] 中文\u2028\\",
                                                    host="例え.テスト"),
          step("click", tab=1, selector=" .b ", host=""), step("click", tab=1, selector="#c", host=None),
          step("click", tab=1, selector="  "), step("click", tab=1), step("click", tab=1, selector=0),
          step("click", tab=1, selector=7)]),
        ("navigation waits for the page to load, and no longer than it says",
         {"replies": dict(reading, executeCdp=[
             {"result": {}}, page(state="loading", title="", url="https://n.example/"),
             page(state="interactive", url="https://n.example/"), page(state="complete", url=""),
             page(state="complete", title="Done", url="https://n.example/done"),
             {"result": {}}, page(state="loading", title="Slow")])},
         [step("navigate", tab=1, url="https://n.example/"), step("navigate", tab=2,
                                                                  url="https://slow.example/"),
          step("navigate", tab=1, url=" "), step("navigate", tab=1), step("navigate", tab=1, url=0)]),
        ("with no host running there is a hint, immediately and with no sleep", {"lsof": ""},
         [step("info"), step("tabs"), step("tab_context", tab=1), step("release"), step("close")]),
        ("a host that turns up on a later call is used", {"lsof": ["", "@hosts"]},
         [step("tabs"), step("tabs"), step("info")]),
        ("a kernel that died is started again, helpers and all", {},
         [step("tabs"), step("kill"), step("tabs"), step("close"), step("tabs")]),
        ("helpers that do not install end that kernel",
         {"helpers": ["nope", "helpers-ready (again)"]}, [step("tabs"), step("tabs")]),
        ("a kernel that fails is not taken for a host that flaps",
         {"replies": dict(reading, getUserTabs=[{"raise": "node_repl eval error: SECRET_KERNEL_BOOM"}, {"result": []}],
                          attach=[{"raise": "node_repl request timed out after 150s: SECRET_TIMEOUT"}, done],
                          turnEnded=[{"raise": "node_repl is not running: SECRET_EXIT"}, done])},
         [step("tabs"), step("tabs"), step("tab_context", tab=1), step("tab_context", tab=1)]),
        ("attach carries a network policy, and a refused one is named without its words",
         {"replies": dict(reading, executeCdp=[page(**text)], attach=[
             failing("Browser attachment requires a network policy. SECRET_UPDATE_HINT"), done])},
         [step("tab_context", tab=6), step("tab_context", tab=6)]),
        ("a tab that cannot be scripted is let go of all the same",
         {"replies": dict(reading, attach=[failing("Cannot access a chrome:// URL")])},
         [step("tab_context", tab=9), step("claim_tab", tab=9), step("held_tabs"), step("close"),
          step("held_tabs")]),
        ("a detach or an end of turn that fails is noted and nothing more",
         {"replies": dict(reading, executeCdp=[page(**text)], detach=[failing("Debugger is not attached")],
                          turnEnded=[failing("No such turn")])},
         [step("tab_context", tab=1), step("claim_tab", tab=2), step("release")]),
        ("a tab id is a number wherever it can be read as one",
         {"replies": dict(reading, executeCdp=[page(**text)])},
         [step("tab_context", tab=tab) for tab in ("abc", " 15 ", "-3", "--5", "\u00b2", 3.0, None, True, "",
                                                   "1e3", "007")]),
        ("what opening a host answers decides whether there is one",
         {"open": [None, "not json", {}, {"path": "p"}, {"path": "p", "info": {"type": "extension",
                                                                                  "name": "Found"}}]},
         [step("info"), step("info"), step("info"), step("tabs")]),
        ("host replies and errors never leak page text, urls or tab ids",
         {"replies": dict(reading,
                          getUserTabs=["[{\"url\": \"https://bank.example/?t=SECRET_NON_DICT\"}]",
                                       failing("unexpected https://bank.example/?t=SECRET_ERR_URL")],
                          claimUserTab=[failing("Tab 4242 is already part of browser session cua-SECRET-OLD"),
                                        done],
                          detach=[failing("could not detach tab 4242 SECRET_DETACH")],
                          executeCdp=[page(title="Emoji", url="https://a.example/",
                                           text="\U0001f600" + "a" * 39999, truncated=True),
                                      page(title="Exact", url="https://a.example/",
                                           text="\U0001f600" + "a" * 39999, truncated=False)])},
         [step("tabs"), step("tabs"), step("tab_context", tab=4242),
          step("tab_context", tab=4242), step("tab_context", tab=4242)]),
    ]


def check_native_browser_client(dumped, browser, work):
    """The client of the extension host, run by both engines against the same lists in
    place of a kernel: every piece of JavaScript it would have run, in order, with what
    it made of the answers, how long it waited and what it noted."""
    sockets = os.path.join(work, "client-sockets")
    os.makedirs(sockets)
    for age, name in enumerate(("first.sock", "second.sock")):
        with open(os.path.join(sockets, name), "w"):
            pass
        os.utime(os.path.join(sockets, name), (1700000000 + age, 1700000000 + age))
    hosts = _lsof(sockets, [(os.getpid(), "ChatGPT for Chrome", ["first.sock", "second.sock"])])
    home = os.path.join(work, "homes", "none")
    for label, script, steps in _native_client_scenarios():
        printed = script.get("lsof", hosts)
        printed = [hosts if text == "@hosts" else text for text in printed] if isinstance(
            printed, list) else printed
        script = dict(script, lsof=printed, directory=sockets)
        with _BrowserFixture(browser, home, printed, sockets), _ListedHost(browser, script) as host:
            ours = json.loads(json.dumps(host.run(steps)))
        _, theirs = dumped("browser-client", dict(script, steps=steps))
        theirs = dict(theirs or {})
        stopped = theirs.pop("stopped", None)
        detail = ""
        for part in ("results", "evals", "slept", "log", "kernels", "closed"):
            a, b = ours.get(part), theirs.get(part)
            if a != b:
                first = next((pair for pair in zip(a, b) if pair[0] != pair[1]), (a, b)) if isinstance(
                    a, list) and isinstance(b, list) else (a, b)
                detail = "%s: %s" % (part, json.dumps(first, ensure_ascii=False)[:600])
                break
        check("browser client: %s (%d steps, %d scripts run)" % (label, len(steps), len(ours["evals"])),
              ours == theirs and stopped == [], detail or stopped)
        if label == "with no host running there is a hint, immediately and with no sleep":
            check("  HOST_HINT is not treated as flapping (no sleep on info, tabs, or tab_context)",
                  not browser._flapping(browser.HOST_HINT) and ours["slept"] == [] and theirs["slept"] == []
                  and ours["results"][0] == {"error": browser.HOST_HINT, "browser": True}
                  and ours["results"][1] == {"error": browser.HOST_HINT, "browser": True}
                  and ours["results"][2] == {"error": browser.HOST_HINT, "browser": True},
                  (ours["slept"], ours["results"][:3]))
        if label == "attach carries a network policy, and a refused one is named without its words":
            attaches = [ran["code"] for ran in ours["evals"] if "__cuaHostCall(\"attach\"" in ran["code"]]
            check("  attach asks for an empty network policy (the extension refuses attach without one)",
                  len(attaches) == 2 and all("{\"tabId\": 6, \"networkPolicy\": {\"constraints\": []}}" in code
                                             for code in attaches), attaches[:1])
            check("  a refused network policy is its own error class",
                  ours["results"][0].get("error") == "attach: network policy refused"
                  and "SECRET_" not in json.dumps(ours), json.dumps(ours["results"][0])[:200])
        if label in ("a kernel that fails is not taken for a host that flaps",
                     "attach carries a network policy, and a refused one is named without its words",
                     "host replies and errors never leak page text, urls or tab ids"):
            blob = json.dumps({"ours": {"results": ours["results"], "log": ours["log"]},
                               "theirs": {"results": theirs["results"], "log": theirs["log"]}})
            leaked = [needle for needle in ("SECRET_", "4242", "bank.example") if needle in blob]
            check("  no secret, url or tab id leaks into client results or logs (%s)" % label,
                  not leaked, (leaked, blob[:400]))
        if label == "host replies and errors never leak page text, urls or tab ids":
            r3, r4 = ours["results"][3]["value"], ours["results"][4]["value"]
            check("  tab_context honours page truncated flag even with 40000 code points (emoji)",
                  r3["truncated"] is True and len(r3["text"]) == 40000
                  and r4["truncated"] is False and len(r4["text"]) == 40000, (r3["truncated"], r4["truncated"]))


class _ListedBrowser(object):
    """Stands where HostClient would for this engine's server: it answers the tools
    from lists and notes what they asked. Where a list has nothing, the call goes
    well. The Swift engine's `--debug-dump calls` has the same."""

    def __init__(self, browser, script):
        from lib.repl import ReplError
        self.refusal, self.failure = browser.BrowserError, ReplError
        self.queues = {name: list(held) if isinstance(held, list) else [held]
                       for name, held in script.items()}
        self.held, self.calls = [], []

    def _answer(self, name, arguments, otherwise):
        self.calls.append({"op": name, "args": list(arguments)})
        queue = self.queues.get(name) or []
        if not queue:
            return otherwise()
        entry = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(entry, dict) and len(entry) == 1:
            if isinstance(entry.get("error"), str):
                raise self.refusal(entry["error"])
            if isinstance(entry.get("fails"), str):
                raise self.failure(entry["fails"])
        return json.loads(json.dumps(entry))

    def info(self):
        return self._answer("info", [], lambda: {"type": "extension", "name": "Listed"})

    def held_tabs(self):
        return sorted(self.held)

    def tabs(self):
        return [tab for tab in self._answer("tabs", [], list) if isinstance(tab, dict)]

    def tab_context(self, tab_id, expected_url=None):
        return self._answer("tab_context", [tab_id, expected_url], lambda: {
            "url": expected_url, "title": "Title", "text": "Text", "truncated": False,
            "held": tab_id in self.held})

    def claim_tab(self, tab_id):
        def claimed():
            if tab_id not in self.held:
                self.held.append(tab_id)
            return {"id": tab_id, "held": True, "heldTabs": sorted(self.held)}
        return self._answer("claim_tab", [tab_id], claimed)

    def release(self):
        released = self._answer("release", [], lambda: sorted(self.held))
        self.held = []
        return released

    def navigate(self, tab_id, url):
        return self._answer("navigate", [tab_id, url], lambda: {
            "id": tab_id, "url": url, "title": "Landed", "readyState": "complete",
            "held": tab_id in self.held})

    def click(self, tab_id, selector, host=None):
        return self._answer("click", [tab_id, selector, host], lambda: {
            "found": True, "tag": "A", "text": "", "id": tab_id, "held": tab_id in self.held})

    def close(self):
        self.calls.append({"op": "close", "args": sorted(self.held)})
        self.held = []


NATIVE_TABS = [
    {"id": 1, "title": "Repo", "url": "https://github.com/a/b?token=secret", "active": True,
     "tabGroup": {"id": 4, "title": "Work"}, "lastOpened": "2026-11-27T10:00:00Z", "windowId": 7},
    {"id": 2, "title": "Gist", "url": "https://Gist.GitHub.com/x", "tabGroup": None},
    {"id": 3, "title": "Bank", "url": "https://bank.example/login"},
    {"id": 4, "title": "", "url": "about:blank"},
    {"id": 5, "title": "Settings", "url": "chrome://settings/"},
    {"id": 6, "title": "Wiki", "url": "https://docs.internal/page"},
    {"id": 7, "title": "Example", "url": "http://Example.org:8080/path?q=1"},
    {"id": 8, "title": "News", "url": "https://news.example.com/"},
    {"id": "nine", "url": "https://github.com/nine"}, {"title": "no id or url"}, {},
]


def _native_browser_scenarios(home, bare):
    """(what is checked, policy, what the browser answers, the calls, one-shot?, home)"""
    sites = {"browser": {"read": ["github.com"], "write": ["example.org"],
                         "deny": ["bank.example", "*.internal"]}}

    def call(tool, **arguments):
        return {"tool": tool, "arguments": arguments}

    def context(tab):
        return call("browser_tab_context", tab_id=tab)

    def navigate(tab, url):
        return call("browser_navigate", tab_id=tab, url=url)

    def click(tab, selector="#go"):
        return call("browser_click", tab_id=tab, selector=selector)

    def page(url, **more):
        return dict({"url": url, "title": "Moved", "text": "words", "truncated": False,
                     "held": False}, **more)

    def landed(url, **more):
        return dict({"id": 7, "url": url, "title": "Arrived", "readyState": "complete",
                     "held": False}, **more)

    tabs = {"tabs": [NATIVE_TABS]}
    every = [
        call("browser_status"), call("browser_tabs"), context("1"), context(2), context(" 3 "),
        context("4"), context("5"), context("6"), context("7"), context("8"), context("nine"),
        context("99"), context(""), context(None), call("browser_tab_context"), context("None"),
        click("7"), click("1"), click("3"), click("4"), click("7", selector="  "),
        call("browser_click", tab_id="7"), click("7", selector=5), click("7", selector=False),
        navigate("7", "http://example.org/next"), navigate("7", " https://Sub.Example.org/x "),
        navigate("7", "https://github.com/"), navigate("7", "https://bank.example/"),
        navigate("1", "http://example.org/"), navigate("4", "http://example.org/from-blank"),
        navigate("5", "https://github.com/from-settings"), navigate("7", "ftp://example.org/"),
        navigate("7", "example.org"), navigate("7", ""), call("browser_navigate", tab_id="7"),
        call("browser_navigate", url="http://example.org/"), navigate("42", "http://example.org/"),
        call("browser_claim_tab", tab_id="7"), call("browser_claim_tab", tab_id="1"),
        call("browser_claim_tab"), context("7"), click("7"), call("browser_status"),
        call("browser_release"), call("browser_release"), call("browser_status"),
        {"tool": "browser_tabs", "arguments": None}, {"tool": "browser_click", "arguments": [1]},
    ]
    return [
        ("sites to read, to write and denied", sites, tabs, every, False, home),
        ("the same from the command line, where no tab can be held", sites, tabs, every, True, home),
        ("open mode: everything but what is denied", dict(sites, mode="open"), tabs, every, False, home),
        ("every site denied", {"mode": "open", "browser": {"deny": ["*"]}}, tabs, every, False, bare),
        ("ask mode with no dialog to show", dict(sites, mode="ask"), tabs, every, False, bare),
        ("the browser switched off by the deny list", dict(sites, mode="open", deny=["BROWSER"]), tabs,
         every, False, home),
        ("wildcards and subdomains",
         {"browser": {"read": ["*.github.com", "example.com"], "write": ["*"],
                      "deny": ["*.bank.example", "gist.github.com"]}}, tabs, every, False, bare),
        ("approvals that are remembered, to write and to read", {"mode": "ask"}, tabs,
         [context("7"), click("7"), context("8"), click("8"), context("1"), call("browser_tabs")],
         False, bare),
        ("a tab that moved to another site before it was read", sites,
         dict(tabs, tab_context=[page("https://github.com/elsewhere"), page("https://gist.github.com/"),
                                 page("http://example.org/now"), page("https://news.example.com/now"),
                                 page("https://bank.example/now"), page("about:blank"), page(None),
                                 page("https://github.com/a", held=True)]),
         [context("1")] * 8 + [call("browser_tabs")], False, bare),
        ("the same in open mode and in ask mode", dict(sites, mode="open"),
         dict(tabs, tab_context=[page("https://news.example.com/now"), page("https://bank.example/now"),
                                 page("about:blank")]),
         [context("1")] * 3, False, bare),
        ("navigation that lands on a site that may not be read", sites,
         dict(tabs, navigate=[landed("http://example.org/next"), landed("https://github.com/login"),
                              landed("https://elsewhere.example/"), landed("https://bank.example/"),
                              landed("about:blank"), landed(None), {"id": 7}]),
         [navigate("7", "http://example.org/next")] * 7, False, bare),
        ("a click, and what the page said of it", sites,
         dict(tabs, click=[{"found": True, "tag": "A", "text": "Next", "id": 7, "held": False},
                           {"found": False, "id": 7, "held": False},
                           {"found": False, "error": "the page moved to another site before the click",
                            "id": 7, "held": False}, {"id": 7}]),
         [click("7", selector="a.more")] * 4, False, bare),
        ("tabs held, and let go of when the server stops", dict(sites, mode="open"), tabs,
         [call("browser_claim_tab", tab_id="7"), call("browser_claim_tab", tab_id="1"),
          call("browser_claim_tab", tab_id="3"), call("browser_status"), context("1")], False, bare),
        ("a browser that is not there, or fails", sites,
         {"tabs": [{"error": browser_hint()}, {"fails": "node_repl is not running"}, [NATIVE_TABS[0]]],
          "info": [{"error": browser_hint()}, {"fails": "node_repl eval error: boom"},
                   {"type": "extension", "family": "chromium", "name": "Chrome"}],
          "tab_context": [{"error": "the tab did not return readable text"}],
          "click": [{"error": "attach: Cannot access a chrome:// URL"}],
          "navigate": [{"fails": "node_repl request timed out after 150s: tools/call"}],
          "claim_tab": [{"error": "claimUserTab: No tab with id: 1"}],
          "release": [{"error": "turnEnded: lost"}, ["x"]]},
         [call("browser_tabs"), call("browser_tabs"), call("browser_status"), call("browser_status"),
          call("browser_status"), context("1"), call("browser_tabs"), call("browser_release"),
          call("browser_release")], False, home),
        ("a tab list that is not one", sites, {"tabs": [[], ["junk", 5, None], {"not": "a list"}]},
         [call("browser_tabs"), context("1"), call("browser_tabs"), call("browser_tabs")], False, bare),
        ("url differentials do not open browser_navigate",
         {"mode": "allowlist", "browser": {"write": ["x.example"]}},
         {"tabs": [[{"id": 1, "title": "X", "url": "https://x.example/"}]]},
         [navigate("1", "https://bank.example\\@x.example/"),
          navigate("1", "https://bank%2Eexample/"),
          navigate("1", "https://\uff42\uff41\uff4e\uff4b.example/"),
          navigate("1", "http://2130706433/"),
          navigate("1", "http://0x7f.1/"),
          navigate("1", "http://0177.0.0.1/")], False, bare),
        ("deny bank.example stops trailing-dot and uppercase-port navigation",
         {"mode": "open", "browser": {"deny": ["bank.example"]}},
         {"tabs": [[{"id": 1, "title": "X", "url": "https://x.example/"}]]},
         [navigate("1", "https://bank.example./x"),
          navigate("1", "https://BANK.example:443/"),
          navigate("1", "https://bank.example\\@x.example/")], False, bare),
        ("wildcard hosts are refused for every browser tool and hidden from tabs",
         {"mode": "open", "browser": {"read": ["*"], "write": ["*", "*.x.example"]}},
         {"tabs": [[{"id": 1, "title": "Star", "url": "https://*/"},
                    {"id": 2, "title": "Wild", "url": "https://*.x.example/"},
                    {"id": 3, "title": "Blank", "url": "about:blank"},
                    {"id": 4, "title": "Ok", "url": "https://ok.example/"}]]},
         [call("browser_tabs"), context("1"), context("2"), click("1"), click("2"),
          call("browser_claim_tab", tab_id="1"),
          navigate("3", "https://*/"), navigate("3", "https://*.x.example/"),
          navigate("4", "https://*/"), navigate("4", "https://foo*bar.example/"),
          context("secret-missing-tab-999")], False, bare),
    ]


def browser_hint():
    from lib import browser
    return browser.HOST_HINT


def check_native_browser_calls(native, source, config, browser, work):
    """Every browser tool, run by both engines against the same stand-in for the
    browser: what each asked of it, what it answers, and what it writes to the audit
    log. The site policy is the policy file's, as for a real call."""
    arch = os.path.join("extension-host", "macos", "arm64", "ChatGPT for Chrome")
    home = _browser_home(work, "tools", None, [os.path.join("openai", "chrome", "26.1120", arch)])
    bare = os.path.join(work, "homes", "none")
    sockets = os.path.join(work, "client-sockets")
    printed = _lsof(sockets, [(os.getpid(), "ChatGPT for Chrome", ["second.sock"]),
                              (1, "node", ["first.sock"])])
    now = int(time.time())
    remembered = {"browser:write:example.org": {"until": now + 600},
                  "browser:read:news.example.com": {"until": now + 600},
                  "browser:write:github.com": {"until": now - 600}}

    def prepare(policy, name):
        path = os.path.join(work, "audit-browser-%s.jsonl" % name)
        if os.path.exists(path):
            os.remove(path)
        with open(config.policy_path(), "w", encoding="utf-8") as fh:
            json.dump(dict({"audit": {"path": path}}, **policy), fh)
        return path

    def ours(policy, script, calls, one_shot, where):
        path = prepare(policy, "python")
        with _BrowserFixture(browser, where, printed, sockets):
            server = source.ComputerUseServer(one_shot=one_shot)
            server.bridge = lambda: _ListedService({})
            server._browser = listed = _ListedBrowser(browser, script)
            results = [_answer_blocks(server.handle_tool_call(
                {"name": call["tool"], "arguments": call["arguments"]})) for call in calls]
            server.shutdown()
        return json.loads(json.dumps(listed.calls)), results, _audit_records(path)

    def theirs(policy, script, calls, one_shot, where):
        path = prepare(policy, "native")
        done = subprocess.run([native, "--debug-dump", "calls"], capture_output=True, timeout=120,
                              env=dict(os.environ, HOME=where),
                              input=json.dumps({"calls": calls, "browser": script, "one_shot": one_shot,
                                                "lsof": printed, "sockets": sockets}).encode("utf-8"))
        try:
            said = json.loads(done.stdout.decode("utf-8"))
        except ValueError:
            return done.stderr.decode("utf-8", "replace")[-300:], [], []
        return said["browser"], [_answer_blocks(r) for r in said["results"]], _audit_records(path)

    try:
        for label, policy, script, calls, one_shot, where in _native_browser_scenarios(home, bare):
            approvals = "remembered" in label
            if approvals:
                with open(config.approvals_path(), "w", encoding="utf-8") as fh:
                    json.dump(remembered, fh)
            mine = ours(policy, script, calls, one_shot, where)
            other = theirs(policy, script, calls, one_shot, where)
            if approvals:
                os.remove(config.approvals_path())
            detail = ""
            for part, a, b in zip(("asked of the browser", "answers", "audit records"), mine, other):
                if a != b:
                    first = next((pair for pair in zip(a, b) if pair[0] != pair[1]),
                                 (len(a), len(b))) if isinstance(b, list) else b
                    detail = "%s: %s" % (part, json.dumps(first, ensure_ascii=False)[:600])
                    break
            check("browser tools: %s (%d calls, %d asked of the browser, %d audit records)"
                  % (label, len(calls), len(mine[0]), len(mine[2])), mine == other, detail)
            if label in ("url differentials do not open browser_navigate",
                         "deny bank.example stops trailing-dot and uppercase-port navigation"):
                check("  and none of those navigations reaches the browser",
                      all(ans["isError"] for ans in mine[1])
                      and all(ans["isError"] for ans in other[1])
                      and not [op for op in mine[0] + other[0] if op.get("op") == "navigate"],
                      (mine[0], mine[1]))
            if label == "navigation that lands on a site that may not be read":
                landed = [ans["blocks"][0] for ans in mine[1]]
                check("  a landing that may not be read names only its site: no url, no title",
                      [page.get("url") for page in landed[:2]] == ["http://example.org/next",
                                                                  "https://github.com/login"]
                      and [page.get("host") for page in landed[2:]] == ["elsewhere.example", "bank.example",
                                                                       "", "", ""]
                      and not any("url" in page or "title" in page for page in landed[2:])
                      and all("only its site is shown" in page.get("hint", "") for page in landed[2:]),
                      json.dumps(landed)[:400])
            if label == "wildcard hosts are refused for every browser tool and hidden from tabs":
                tabs_out = mine[1][0]["blocks"][0]
                check("  wildcard tabs are hidden, all wildcard calls refused, and missing tab_id is not echoed",
                      [t["id"] for t in tabs_out["tabs"]] == [3, 4] and tabs_out["hidden"] == 2
                      and all(ans["isError"] for ans in mine[1][1:])
                      and all(ans["isError"] for ans in other[1][1:])
                      and not [op for op in mine[0] + other[0]
                               if op.get("op") in ("tab_context", "click", "claim_tab", "navigate")]
                      and "secret-missing-tab-999" not in json.dumps(mine[1:])
                      and "secret-missing-tab-999" not in json.dumps(other[1:]),
                      (tabs_out, mine[0], mine[1][-1]))
            leaked = [record for record in mine[2] + (other[2] if isinstance(other[2], list) else [])
                      if "secret" in json.dumps(record)]
            if leaked:
                check("no audit record carries a tab's full url", False, leaked[:1])
    finally:
        os.remove(config.policy_path())


def check_native_browser_ways_in(native, run, config, work):
    """What a browser tool does before it needs a browser, through the real ways in: one
    call from the command line, and an MCP session whose policy file breaks under it.

    These are the engines themselves and no stand-in, so nothing here may get as far
    as a browser even if a refusal were lost: every call is one that is refused on
    its arguments or lets go of nothing, the policy switches the browser tools off
    behind that, and the home folder has no runtime to start a kernel from."""
    env = dict(os.environ, HOME=os.path.join(work, "homes", "none"), CUA_DAEMON_IDLE="0")
    path = config.policy_path()
    off = "The browser is on the local deny list (%s)." % path
    engines = ([sys.executable, LAUNCHER], [native])
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"deny": ["Browser"]}, fh)
    try:
        asked = [("browser_claim_tab", {"tab_id": "1"}), ("browser_release", {}),
                 ("browser_navigate", {"tab_id": "1", "url": "chrome://settings"}),
                 ("browser_click", {"tab_id": "1", "selector": ""}), ("browser_tabs", {}),
                 ("browser_tab_context", {"tab_id": "1"})]
        answers = []
        for program in engines:
            said = []
            for tool, arguments in asked:
                done = run(program=program + ["--call", tool, "--json", json.dumps(arguments)], env=env)
                try:
                    said.append((done.returncode, _payload_text(json.loads(done.stdout.decode("utf-8")))))
                except ValueError:
                    said.append((done.returncode, done.stderr.decode("utf-8", "replace")[-200:]))
            answers.append(said)
        theirs = answers[1]
        check("one call from the command line: no tab can be held, and nothing is left to release",
              answers[0] == theirs and [code for code, _ in theirs] == [1, 0, 1, 1, 1, 1]
              and theirs[0][1].startswith("browser_claim_tab needs a long-running MCP server")
              and json.loads(theirs[1][1]) == {"released": []}
              and [text for _, text in theirs[2:]] == ["url must be an absolute http(s) URL",
                                                       "selector is required", off, off],
              [pair for pair in zip(*answers) if pair[0] != pair[1]][:1] or theirs)

        def call(number, tool, arguments):
            return {"jsonrpc": "2.0", "id": number, "method": "tools/call",
                    "params": {"name": tool, "arguments": arguments}}

        messages = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                        "clientInfo": {"name": "smoke", "version": "0"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            call(2, "browser_release", {}), call(3, "browser_tab_context", {}),
            call(4, "browser_claim_tab", {"tab_id": " "}), call(5, "browser_click", {"tab_id": "1"}),
            call(6, "browser_navigate", {"tab_id": "1"}),
            call(7, "browser_navigate", {"tab_id": "1", "url": "example.org/x"}),
            call(8, "browser_navigate", {"url": "file:///etc/hosts"}), call(9, "browser_tabs", {}),
            call(10, "browser_claim_tab", {"tab_id": "7"}),
            call(11, "browser_click", {"tab_id": "7", "selector": "#go"}),
            call(12, "browser_navigate", {"tab_id": "7", "url": "https://example.org/"}),
        ]
        sent = ("\n".join(json.dumps(message) for message in messages) + "\n").encode("utf-8")
        sessions = []
        for program in engines:
            said = run(program=program, sent=sent, env=env)
            texts = {}
            for line in said.stdout.decode("utf-8").split("\n"):
                if line.strip():
                    message = json.loads(line)
                    texts[message.get("id")] = (bool((message.get("result") or {}).get("isError")),
                                                _first_text(message))
            sessions.append((said.returncode, texts))
        told = sessions[1][1]
        check("an MCP session: a browser tool is refused on its arguments, or by the policy, before a "
              "browser is looked for (%d calls)" % (len(messages) - 2),
              sessions[0] == sessions[1] and sessions[1][0] == 0
              and json.loads((told.get(2) or (0, "null"))[1]) == {"released": []}
              and [told.get(number) for number in range(3, 13)] == [(True, text) for text in (
                  "tab_id is required", "tab_id is required", "selector is required", "url is required",
                  "url must be an absolute http(s) URL", "url must be an absolute http(s) URL",
                  off, off, off, off)],
              [(key, sessions[0][1].get(key), told.get(key)) for key in sorted(told)
               if sessions[0][1].get(key) != told.get(key)][:1] or told)

        heard = []
        for program in (None, [native]):
            session, said = Session(env, 20, program=program), []
            try:
                session.request(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                                  "clientInfo": {"name": "smoke", "version": "0"}})
                said.append(_first_text(session.call_tool(2, "browser_release", {})))
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write("{ not a policy")
                for number, tool in ((3, "get_app_state"), (4, "browser_tabs")):
                    said.append((_first_text(session.call_tool(number, tool, {})) or "").split("\n")[-1])
                said.append(_first_text(session.call_tool(5, "browser_release", {})))
            finally:
                session.close()
                with open(path, "w", encoding="utf-8") as fh:
                    json.dump({"deny": ["Browser"]}, fh)
            heard.append(said)
        stopped = "Nothing runs until the policy file is fixed."
        check("a policy file that breaks stops every tool but the one that lets tabs go",
              heard[0] == heard[1] and len(heard[1]) == 4 and heard[1][1:3] == [stopped, stopped]
              and json.loads(heard[1][0] or "null") == {"released": []} == json.loads(heard[1][3] or "null"),
              heard)
    finally:
        if os.path.exists(path):
            os.remove(path)


# What an MCP host says to a server, and a few things one should not.
NATIVE_MCP = [
    {"jsonrpc": "2.0", "id": 1, "method": "initialize",
     "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                "clientInfo": {"name": "smoke", "version": "0"}}},
    {"jsonrpc": "2.0", "method": "notifications/initialized"},
    {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "nope", "arguments": {}}},
    {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
     "params": {"name": "get_app_state", "arguments": {}}},
    {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
     "params": {"name": "click", "arguments": [1]}},
    {"jsonrpc": "2.0", "id": "six", "method": "ping"},
    {"jsonrpc": "2.0", "id": 7, "method": "sampling/createMessage", "params": {}},
    {"jsonrpc": "2.0", "id": 8, "method": "resources/list"},
    {"jsonrpc": "2.0", "id": 9, "method": "prompts/list", "params": {}},
    {"jsonrpc": "2.0", "id": 10, "method": "initialize", "params": {"protocolVersion": "1999-01-01"}},
    {"jsonrpc": "2.0", "id": 11, "result": {}},
    {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 4}},
    [1, 2],
]


def check_native_stdio(run):
    """A whole MCP session with each engine, none of it reaching the service."""
    sent = ("\n".join(json.dumps(message) for message in NATIVE_MCP)
            + "\nnot json\n\n").encode("utf-8")
    sessions = []
    for program in ([sys.executable, LAUNCHER], None):
        said = run(program=program, sent=sent)
        answers = {}
        for line in said.stdout.decode("utf-8").split("\n"):
            if line.strip():
                message = json.loads(line)
                # This engine adds its traceback to an error; the other has none to add.
                (message.get("error") or {}).pop("data", None)
                answers[str(message.get("id"))] = message
        sessions.append((said.returncode, answers))
    (ours_code, ours), (theirs_code, theirs) = sessions
    check("an MCP session gets the same answers from both: handshake, tools, errors (%d answers)"
          % len(theirs), ours == theirs and (ours_code, theirs_code) == (0, 0)
          and sorted(theirs) == sorted(str(m["id"]) for m in NATIVE_MCP
                                       if isinstance(m, dict) and "id" in m and "method" in m),
          [(key, ours.get(key), theirs.get(key)) for key in sorted(set(ours) | set(theirs))
           if ours.get(key) != theirs.get(key)][:1] or (ours_code, theirs_code))


def check_native_daemon(run):
    """The two engines' resident processes share a socket and a protocol. Each is to the
    other a daemon of another build: it turns the caller away and makes room. The tool
    asked for fails before it needs the service, so none is started."""
    from lib import config, daemon
    if len(os.path.join(config.state_dir(), "daemon.sock").encode("utf-8")) > SOCKET_PATH_MAX:
        print("      (the temporary folder is too deep for a unix socket; the daemons are not compared)")
        return
    env = dict(os.environ, CUA_DAEMON_IDLE="30")
    asked = ("--call", "get_app_state", "--json", "{}")
    python = [sys.executable, LAUNCHER]

    def resident():
        return (daemon.ping() or {}).get("pid")

    def called(program):
        said = run(*asked, program=program and program + list(asked), env=env)
        try:
            payload = json.loads(said.stdout.decode("utf-8"))
        except ValueError:
            payload = {}
        text = str(((payload.get("content") or [{}])[0]).get("text"))
        return (said.returncode, payload.get("isError"), text), resident()

    try:
        first, swift = called(None)
        again, same = called(None)
        check("its --call is served by a resident process of its own, which stays",
              first == again == (1, True, "app is required") and swift and same == swift,
              (first, again, swift, same))
        ours, python_pid = called(python)
        check("this engine's caller is turned away by it and starts this engine's own",
              ours == first and python_pid and python_pid != swift, (ours, swift, python_pid))
        back, swift_again = called(None)
        check("and the other way round",
              back == first and swift_again and swift_again not in (swift, python_pid),
              (back, python_pid, swift_again))
        stopped = run("--stop-daemon", env=env)
        check("--stop-daemon ends it, and then there is none for either engine",
              stopped.stdout.strip() == b"daemon stopped" and resident() is None
              and run("--stop-daemon", env=env).stdout.strip() == b"no daemon is running"
              and run(program=python + ["--stop-daemon"], env=env).returncode == 0
              and resident() is None, stopped.stdout)
    finally:
        daemon.stop()


# What a policy file may hold for --manage: the user's own document, written oddly.
MANAGE_FULL = ('{\n "note": "caf\\u00e9 \U0001F600 \\"q\\"", "screenshots_keep": 5,'
               ' "allow": ["TextEdit", "com.apple.Notes"], "mode": "ASK",\r\n'
               ' "approvals": {"timeout": 30, "prompt": "terminal", "persist": false, "extra": [1.50, 1e5, -0]},\n'
               ' "audit": {"enabled": true, "path": "", "keep": 1E2},\n'
               ' "browser": {"read": ["GitHub.com", "https://Example.org/a", " "], "write": ["*.Internal"],'
               ' "deny": ["bank.example", "bank.example"]},\n'
               ' "tiny": 1e-7, "deny": [], "screen_deny": ["Mail"], "a": {"b": 1, "a": 2}, "a": {"c": 0.1e1}}')
# Python 3.13 words a trailing comma its own way; this engine speaks as 3.9 to 3.12 do.
MANAGE_BROKEN = [b"{not json", b"", b"\xef\xbb\xbf{}", b"[1, 2", b'{"mode": "ask",\r\n "allow": [x]}',
                 b"\xff{}", b'{"a": "\xe4\xb8"}', b'{"a": "\\u12"}'] + (
    [b'{"a": 1,}'] if sys.version_info < (3, 13) else [])
MANAGE_REFUSED = [{"mode": "anything"}, {"mode": None}, {"mode": "it's"}, {"screenshots_keep": True},
                  {"screenshots_keep": "5"}, {"screenshots_keep": -1}, {"screenshots_keep": 2.5},
                  {"screenshots_keep": {"b": [1, "x'"], "a": None}}, {"browser": []}, {"browser": None},
                  {"browser": {"deny": "x"}}, {"browser": {"deny": ""}}, {"browser": {"read": 0}},
                  {"browser": {"write": False}}, {"browser": {"deny": {}}}, {"browser": {"deny": None}},
                  {"browser": {"read": ["http://[::1/"]}},
                  {"browser": {"write": ["localhost:3000"]}}, {"browser": {"deny": ["github.com/x"]}},
                  {"browser": {"deny": ["\uff42\uff41\uff4e\uff4b.example"]}},
                  {"browser": {"deny": ["*..x.example"]}}, {"browser": {"deny": ["."]}},
                  {"browser": {"deny": ["..."]}},
                  {"browser": {"read": ["*."]}}, {"browser": {"write": [5]}},
                  {"approvals": 5}, {"approvals": None}, {"approvals": {"timeout": "soon"}},
                  {"approvals": {"timeout": "30"}}, {"approvals": {"timeout": 30.0}},
                  {"approvals": {"timeout": True}}, {"approvals": {"temporary_minutes": False}},
                  {"approvals": {"persist": 0}}, {"approvals": {"persist": "false"}},
                  {"approvals": {"persist": None}},
                  {"audit": 5}, {"audit": None}, {"audit": []}, {"audit": {"path": 7}},
                  {"audit": {"path": True}}, {"audit": {"enabled": "false"}},
                  {"audit": {"enabled": 0}}, {"audit": {"enabled": None}}]
MANAGE_SET_REFUSED = [{"mode": "anything"}, {"allow": "x"}, {"allow": [1]}, {"deny": None},
                      {"screenshots": "video"}, {"screenshots": "TEXT"}, {"screenshots": 5},
                      {"audit": 5}, {"audit": None}, {"audit": []}, {"audit": {"path": 7}},
                      {"audit": {"enabled": "false"}}, {"audit": {"enabled": 0}}, {"audit": {"enabled": None}},
                      {"approvals": []}, {"approvals": None}, {"approvals": {"persist": 0}},
                      {"approvals": {"persist": "false"}}, {"approvals": {"timeout": True}},
                      {"approvals": {"timeout": 30.0}}, {"approvals": {"timeout": "30"}},
                      {"screenshots_keep": True},
                      {"browser": None}, {"browser": {"read": "x"}}, {"browser": {"deny": ""}},
                      {"browser": {"read": 0}}, {"browser": {"write": False}}, {"browser": {"deny": {}}},
                      {"browser": {"deny": None}}, {"browser": {"read": ["http://[::1/"]}},
                      {"browser": {"write": ["localhost:3000"]}},
                      {"browser": {"deny": ["github.com/x"]}},
                      {"browser": {"deny": ["\uff42\uff41\uff4e\uff4b.example"]}},
                      {"browser": {"deny": ["*..x.example"]}}, {"browser": {"deny": ["..."]}},
                      {"browser": {"read": ["*."]}}, {"browser": {"write": [5]}},
                      {"browser": {"deny": [None]}}, {"approvals": {"timeout": "soon"}}]
MANAGE_SET_SHAPES = [b"[]", b'"x"', b"1", b"{", b"", b"  \n", None, b'{"a": 1} x', b"\xff", b"{\xe4\xb8 1}",
                     b"\xef\xbb\xbf{}"]
MANAGE_SET = ('{"screen_deny": [], "browser": {"read": ["https://GitHub.com/x"]}, "zeta": [1.50, 1e5, -0, 1E2,'
              ' 0.1e1, 5e-324, 1e16, 1.7976931348623157e308], "mode": "ASK", "allow": ["\\u5907\\u5fd8\\u5f55",'
              ' "it\'s \\"x\\"\\n\\t\\u0001"], "approvals": {"prompt": "x", "timeout": 5}, "note": "x", "note": "y",'
              ' "audit": {"path": ""}, "screenshots": "text"}')


def _read_text(content):
    return content.encode("utf-8") if isinstance(content, str) else content


def check_native_manage(native, work):
    """`--manage` from both engines on the same files: the answers, the exit codes, the
    words of a refusal, the files written and the audit records. `--remove-agent` is
    never run: it unloads the user's own LaunchAgent, whatever HOME says. Only what it
    would do is compared."""
    import base64
    import io
    from lib import config, guard
    python = [sys.executable, LAUNCHER]
    policy, approvals = config.policy_path(), os.path.join(config.state_dir(), "approvals.json")
    audit = os.path.join(config.state_dir(), "audit.jsonl")
    custom = os.path.join(work, "custom-audit.jsonl")
    # A HOME of its own: the status looks for the service's socket and the dialog's lock under it.
    # No locale, as the console app starts it: Python then reads stdin's stray bytes as characters.
    env = {key: value for key, value in os.environ.items() if key not in ("LANG", "LC_ALL", "LC_CTYPE")}
    env["HOME"] = os.path.join(work, "manage-home")
    os.makedirs(env["HOME"], exist_ok=True)
    now = int(time.time())
    held = {"com.apple.TextEdit": {"until": now + 3600}, "browser:read:github.com": {"until": now + 3600},
            "browser:write:x.example": {"until": now - 3600}, "browser:read": {"until": now + 3600},
            "browser::y.example": {"until": "9999999999"}, "old": "accepted", "five": 5,
            "z": {"until": " 9999999999 "}, "s": {"until": "soon"}, "n": {"until": None}, "m": {},
            "b": {"until": True}, "f": {"until": 1.5e10}, "é": {"until": now + 3600, "by": "café"},
            "u": {"until": "1_0000000000"}, "list": [1]}
    held_text = json.dumps(held, indent=1).encode("utf-8")
    base = b'{"mode": "open", "audit": {"enabled": true}}'

    def put(path, content):
        for leftover in (path, path + ".tmp"):
            if os.path.isdir(leftover) and not os.path.islink(leftover):
                os.chmod(leftover, 0o755)
                shutil.rmtree(leftover)
            elif os.path.lexists(leftover):
                os.remove(leftover)
        if content is not None:
            with open(path, "wb") as fh:
                fh.write(content if isinstance(content, bytes) else content.encode("utf-8"))

    def normal(operation, answer):
        if operation == "status" and isinstance(answer, dict):
            # Each engine's own name and its own way in, and what is not the same at two moments.
            answer = {key: value for key, value in answer.items()
                      if key not in ("engine", "vendorHint", "servicePids")}
        return answer

    def run_both(case):
        label, operation, sent = case["label"], case["op"], case.get("sent")
        results = []
        for program in (python, [native]):
            for path in (audit, custom):
                put(path, None)
            put(policy, case.get("policy"))
            put(approvals, case.get("approvals"))
            caller = dict(env, **case.get("env", {}))
            undo = case["prepare"]() if case.get("prepare") else None
            try:
                feed = {"stdin": subprocess.DEVNULL} if sent is None else {
                    "input": sent if isinstance(sent, bytes) else json.dumps(sent).encode("utf-8")}
                done = subprocess.run(program + ["--manage", operation], capture_output=True, timeout=120,
                                      env=caller, **feed)
                written = caller.get("CUA_MCP_POLICY", policy)
                try:
                    answer = json.loads(done.stdout.decode("utf-8"))
                except ValueError:
                    answer = None
                results.append({"code": done.returncode, "answer": normal(operation, answer),
                                "policy": _read(written), "policy.tmp": os.path.lexists(written + ".tmp"),
                                "approvals": _read(approvals),
                                "audit": _audit_records(audit) + _audit_records(custom)})
            finally:
                if undo:
                    undo()
        return results

    def compare(label, cases):
        differing = []
        for case in cases:
            ours, theirs = run_both(case)
            if case.get("crash"):
                # The Python engine stops on a traceback with nothing on stdout; this one says why.
                theirs = dict(theirs, answer=None if theirs["answer"] == {
                    "ok": False, "error": case["crash"]} else theirs["answer"])
            if case.get("unchanged") and theirs["policy"] != _read_text(case.get("policy")):
                differing.append((case["label"], "the policy file was changed"))
            if case.get("answer") is False:
                # Python writes these numbers back as they were; this engine's answer is plain
                # JSON, which has no infinity and no integer that long. The file must agree.
                ours, theirs = (dict(said, answer=(said["answer"] or {}).get("ok")) for said in (ours, theirs))
            if ours != theirs:
                differing.append((case["label"], {key: (ours[key], theirs[key]) for key in ours
                                                  if ours[key] != theirs[key]}))
        check("--manage %s: the same from both (%d cases)" % (label, len(cases)), not differing,
              json.dumps(differing[:1], default=repr, ensure_ascii=False)[:900])
        return differing

    def readonly(path):
        def prepare():
            os.makedirs(path, exist_ok=True)
            os.chmod(path, 0o555)
            return lambda: os.chmod(path, 0o755)
        return prepare

    def unreadable():
        os.chmod(policy, 0)
        return lambda: os.chmod(policy, 0o644)

    def folder(path):
        def prepare():
            os.makedirs(path, exist_ok=True)
        return prepare

    def text(value):
        return json.dumps(value)

    compare("policy-get", [
        {"label": "no file", "op": "policy-get"},
        {"label": "an empty one", "op": "policy-get", "policy": "{}"},
        {"label": "one written by hand", "op": "policy-get", "policy": MANAGE_FULL},
        {"label": "every kind of entry in a list", "op": "policy-get", "policy": text(
            {"allow": [1, True, None, {"a": 1}, [1, "x"], 1.5, "é", 1e16, "\u200b"], "deny": "Notes",
             "screen_deny": 0, "screenshots": 5})},
        {"label": "a folder where the file would be", "op": "policy-get", "prepare": folder(policy)},
        {"label": "a file that may not be read", "op": "policy-get", "policy": "{}", "prepare": unreadable},
    ] + [{"label": "broken %r" % raw, "op": "policy-get", "policy": raw} for raw in MANAGE_BROKEN]
      + [{"label": "not an object %s" % raw, "op": "policy-get", "policy": raw} for raw in ("[]", '"x"', "null")]
      + [{"label": "refused %s" % text(stored), "op": "policy-get", "policy": text(stored)}
         for stored in MANAGE_REFUSED])

    compare("paths and status", [
        {"label": "paths, no file", "op": "paths"},
        {"label": "paths, broken", "op": "paths", "policy": "{"},
        {"label": "paths, an audit path", "op": "paths", "policy": text({"audit": {"path": custom}})},
        {"label": "paths, an empty audit path", "op": "paths", "policy": text({"audit": {"path": ""}})},
        {"label": "paths, an audit path that is a number", "op": "paths", "policy": text({"audit": {"path": 7}})},
        {"label": "paths, an empty audit setting", "op": "paths", "policy": text({"audit": []})},
        {"label": "paths, an audit setting that is a number", "op": "paths", "policy": text({"audit": 5})},
        {"label": "status, no file", "op": "status"},
        {"label": "status, broken", "op": "status", "policy": "{\n  \"mode\": open\n}"},
        {"label": "status, refused", "op": "status", "policy": text({"mode": "nope"})},
        {"label": "status, bad audit", "op": "status", "policy": text({"audit": 5})},
        {"label": "status, ask", "op": "status", "policy": text(
            {"mode": "ask", "screenshots": "TEXT", "approvals": {"temporary_minutes": 90}})},
        {"label": "vendor, no runtime of its own", "op": "vendor"},
    ])

    stored = text({"mode": "open", "allow": ["Notes"]})
    compare("policy-set", [
        {"label": "a good one", "op": "policy-set", "policy": base,
         "sent": dict(json.loads(base), browser={"read": ["https://GitHub.com/x"]})},
        {"label": "keys in any order, numbers as anyone writes them", "op": "policy-set", "policy": base,
         "sent": MANAGE_SET.encode("utf-8")},
        {"label": "numbers past what an answer carries", "op": "policy-set", "policy": base,
         "sent": b'{"big": 123456789012345678901, "far": [1e400, -1e400, NaN], "mode": "open"}', "answer": False},
        {"label": "an empty one", "op": "policy-set", "policy": base, "sent": {}},
        {"label": "to an audit log of its own", "op": "policy-set", "policy": base,
         "sent": {"mode": "ask", "audit": {"path": custom}}},
        {"label": "with the audit log off", "op": "policy-set", "policy": base,
         "sent": {"mode": "ask", "audit": {"enabled": False}}},
        {"label": "where the file is a folder", "op": "policy-set", "sent": {"mode": "open"},
         "prepare": folder(policy)},
        {"label": "where the temporary file is a folder", "op": "policy-set", "policy": base,
         "sent": {"mode": "open"}, "prepare": folder(policy + ".tmp")},
        {"label": "into a folder that may not be written", "op": "policy-set", "sent": {"mode": "open"},
         "env": {"CUA_MCP_POLICY": os.path.join(work, "locked", "policy.json")},
         "prepare": readonly(os.path.join(work, "locked"))},
        {"label": "under a file", "op": "policy-set", "sent": {"mode": "open"}, "policy": base,
         "env": {"CUA_MCP_POLICY": os.path.join(policy, "deeper", "policy.json")}},
        {"label": "into folders not there yet", "op": "policy-set", "sent": {"mode": "open"},
         "env": {"CUA_MCP_POLICY": os.path.join(work, "new", "er", "policy.json")},
         "prepare": lambda: shutil.rmtree(os.path.join(work, "new"), ignore_errors=True)},
    ] + [{"label": "refused %s" % text(change), "op": "policy-set", "policy": stored, "unchanged": True,
          "sent": dict(json.loads(stored), **change)} for change in MANAGE_SET_REFUSED]
      + [{"label": "not an object %r" % raw, "op": "policy-set", "policy": stored, "sent": raw,
          "unchanged": True} for raw in MANAGE_SET_SHAPES])
    unreadable_case = {"label": "unreadable browser entry", "op": "policy-set", "policy": stored,
                       "sent": {"mode": "open", "browser": {"deny": ["http://[::1/"]}}}
    bad_py, bad_sw = run_both(unreadable_case)
    expected_err = ("codex-computer-use: policy.browser.deny must contain host patterns or "
                    "http(s) URLs, got 'http://[::1/'")
    check("policy-set refuses an unreadable browser entry in the same words and leaves the file untouched",
          bad_py == bad_sw and bad_py["code"] == 1
          and bad_py["answer"] == {"ok": False, "error": expected_err}
          and bad_py["policy"] == _read_text(stored) and not bad_py["audit"],
          (bad_py, bad_sw))
    # Item 2 independent security check: invalid audit / approvals / browser fail startup, policy-set, policy-get.
    bad_nested = [{"audit": 5}, {"audit": {"path": 7}}, {"audit": {"enabled": "false"}},
                  {"approvals": {"persist": "false"}}, {"browser": {"deny": ""}}]
    nested_fail = []
    for bad_pol in bad_nested:
        got_get = run_both({"label": "bad-nested-get", "op": "policy-get", "policy": text(bad_pol)})
        got_set = run_both({"label": "bad-nested-set", "op": "policy-set", "policy": stored,
                            "sent": bad_pol, "unchanged": True})
        if got_get[0] != got_get[1] or not got_get[0]["answer"].get("error"):
            nested_fail.append(("policy-get", bad_pol, got_get))
        if got_set[0] != got_set[1] or got_set[0]["code"] != 1 or got_set[0]["policy"] != _read_text(stored):
            nested_fail.append(("policy-set", bad_pol, got_set))
        put(policy, text(bad_pol))
        for who, prog in (("python", python), ("native", [native])):
            started = subprocess.run(prog, capture_output=True, timeout=30, env=env, input=b"")
            if started.returncode == 0 or not started.stderr.strip():
                nested_fail.append(("startup-" + who, bad_pol, (started.returncode, started.stderr)))
    put(policy, None)
    check("invalid audit, approvals and browser shapes fail startup, policy-set and policy-get on both engines",
          not nested_fail, nested_fail[:1])
    shutil.rmtree(os.path.join(work, "new"), ignore_errors=True)

    compare("approvals", [
        {"label": "of every kind", "op": "approvals", "approvals": held_text},
        {"label": "none", "op": "approvals"},
        {"label": "a broken file", "op": "approvals", "approvals": b"{"},
        {"label": "not an object", "op": "approvals", "approvals": b"[1]"},
    ])

    revoke = [({"keys": ["com.apple.TextEdit"]}, base), ({"keys": ["absent"]}, base),
              ({"keys": ["é", "é", "browser:read:github.com", "old"]}, base),
              ({"all": True}, base), ({}, base), ({"keys": None}, base), ({"all": 1, "keys": ["m"]}, base),
              ({"all": False}, base), ({"all": 1}, base), ({"all": "true"}, base), ({"keys": []}, base),
              ({"all": False, "keys": ["m"]}, base), ({"keys": "x"}, base), ({"keys": [1]}, base),
              ({"keys": ["m", None]}, base), ([], base),
              ({"keys": ["m"]}, b"{"), ({"keys": ["m"]}, text({"audit": {"enabled": False}})),
              ({"keys": ["m"]}, text({"audit": {"path": custom}})), ({"keys": ["m"]}, None)]
    compare("approval-revoke", [
        {"label": "%s under %s" % (text(sent), policy_text), "op": "approval-revoke", "sent": sent,
         "policy": policy_text, "approvals": held_text} for sent, policy_text in revoke
    ] + [
        {"label": "nothing sent", "op": "approval-revoke", "approvals": held_text},
        {"label": "from a broken file", "op": "approval-revoke", "approvals": b"{", "sent": {"all": True}},
        {"label": "with nothing on file", "op": "approval-revoke", "sent": {"all": True}},
        {"label": "an audit setting that is a number", "op": "approval-revoke", "sent": {"keys": ["m"]},
         "policy": text({"audit": 5}), "approvals": held_text},
        {"label": "where the temporary file is a folder", "op": "approval-revoke", "sent": {"keys": ["m"]},
         "approvals": held_text, "prepare": folder(approvals + ".tmp")},
    ])
    # Follow-up E: browser: prefix followed by a combining mark or ZWJ matches Python in approvals.
    comb_appr = json.dumps({"browser:\u0301read:a.example": {"until": now + 3600},
                            "browser:\u200dread:b.example": {"until": now + 3600}},
                           ensure_ascii=False).encode("utf-8")
    comb_res = run_both({"label": "approvals combining", "op": "approvals", "approvals": comb_appr})
    check("manage approvals agrees on browser: prefix followed by combining mark or ZWJ",
          comb_res[0] == comb_res[1]
          and all(item["kind"] == "browser" for item in comb_res[0]["answer"]["approvals"]),
          comb_res)
    # Independent security checks: only `"all": true` revokes everything, and duplicate keys revoke once.
    non_all = [{}, {"keys": None}, {"all": False}, {"all": 1}, {"all": "true"}]
    bad_revoke = []
    for sent in non_all:
        for who, got in zip(("python", "native"), run_both(
                {"label": "refuse", "op": "approval-revoke", "sent": sent, "policy": base, "approvals": held_text})):
            if (got["code"] != 1
                    or got["answer"] != {"ok": False, "error": 'pass {"keys": [...]} or {"all": true}'}
                    or got["approvals"] != held_text or got["audit"]):
                bad_revoke.append((who, sent, got))
    check("approval-revoke refuses {}, {keys: null}, {all: false/1/'true'} without touching approvals.json",
          not bad_revoke, bad_revoke[:1])
    dup = run_both({"label": "dup", "op": "approval-revoke", "sent": {"keys": ["é", "é", "absent"]},
                    "policy": base, "approvals": held_text})
    check("approval-revoke with a duplicate key removes and audits it once",
          all(got["code"] == 0 and got["answer"] == {"ok": True, "removed": ["é"]}
              and got["audit"] == [{"event": "approval_revoked", "target": "é"}] for got in dup), dup)
    put(policy, None)
    put(approvals, None)

    said = [subprocess.run(program + argv, capture_output=True, timeout=60, env=env, stdin=subprocess.DEVNULL)
            for argv in (["--manage", "nope"], ["--manage"]) for program in (python, [native])]
    check("an operation that does not exist is refused by both, before anything runs",
          [done.returncode for done in said] == [2, 2, 2, 2]
          and all(b"invalid choice: 'nope' (choose from 'paths'" in done.stderr for done in said[:2])
          and all(b"expected one argument" in done.stderr for done in said[2:]),
          [done.stderr[-160:] for done in said])

    # What --remove-agent would do, held against what guard.uninstall_agent does: read
    # from its helpers, never by calling it.
    home = os.path.join(work, "agent-home")
    agents = os.path.join(home, "Library", "LaunchAgents")
    os.makedirs(agents)
    kept_home, differing = os.environ.get("HOME"), []
    failure = str(OSError(13, os.strerror(13), "/x/it's.plist"))
    try:
        os.environ["HOME"] = home
        legacy = guard.agent_plist_path(guard.LEGACY_AGENT_LABELS[0])
        for present in ([], [legacy], [guard.agent_plist_path()], [legacy, guard.agent_plist_path()]):
            for path in (legacy, guard.agent_plist_path()):
                put(path, b"<plist/>" if path in present else None)
            steps, words = [], []
            for label in guard.LEGACY_AGENT_LABELS:
                path = guard.agent_plist_path(label)
                if os.path.isfile(path):
                    steps += [["bootout", "%s/%s" % (guard._domain(), label)], ["remove", path]]
                    words += [["retired legacy LaunchAgent %s" % label, None],
                              ["could not remove legacy LaunchAgent %s: %s" % (path, failure), None]]
            steps.append(["bootout", guard._agent_target()])
            if os.path.isfile(guard.agent_plist_path()):
                steps.append(["remove", guard.agent_plist_path()])
                words += [["removed %s" % guard.agent_plist_path(), None],
                          [None, "could not remove %s: %s" % (guard.agent_plist_path(), failure)]]
            ours = {"steps": steps, "words": words, "done": "LaunchAgent removed"}
            done = subprocess.run([native, "--debug-dump", "remove-agent"], capture_output=True, timeout=60,
                                  env=dict(os.environ), input=json.dumps({"failure": failure}).encode("utf-8"))
            try:
                theirs = json.loads(done.stdout.decode("utf-8"))
            except ValueError:
                theirs = done.stderr[-300:]
            if ours != theirs:
                differing.append((present, ours, theirs))
    finally:
        if kept_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = kept_home
    check("--remove-agent would unload and delete the same, and say the same (%d layouts; not run)" % 4,
          not differing, differing[:1])

    # The Python standard library's own words and spellings, which --manage passes on.
    texts = [b'{"a":1,}', b"[1,]", b"[1,2", b'{"a" 1}', b'"\\u12"', b'"\\x"', b'"a\x01"', b"{", b"[", b"", b" ",
             b"\xef\xbb\xbf{}", b"{} x", b"nul", b"-", b"01", b"1.", b"1e", b"[1 2]", b'{"a":}', b"{1:2}", b'"abc',
             b'"\\ud83d\\ude00"', b'"\\ud83d\\ude0"', b'"\\ud83d\\uzz00"', b"[NaN, -Infinity]",
             b"Infinity", b'{"b": 1, "a": {"d": [], "c": {}}, "\xc3\xa9": "\\u200b\\u00a0\\u2028 \\u0001\\u007f"}',
             b'{"a": 1, "a": 2, "b": 3}', b'["it\'s", "say \\"x\\"", "both \' \\"", "\\\\", "\\/"]',
             b'\n\n  {"a"\n  : x}', b"[1.e3]", b"[1e+]", b"[.5]", b'{"a": 1 "b": 2}', b"[1, 2,, 3]",
             b'"tab\there"', b'{"\\u0000": 0}', b"[true, false, null, -3, 2.5]"]
    if sys.version_info >= (3, 13):
        texts = texts[2:]
    if PYTHON_39:
        texts.append(b'"\\ud83d\\ude00')  # later: an unterminated string, not a bad escape
    numbers = ["1.50", "1e5", "-0", "-0.0", "1e400", "-1e400", "1e-400", "5e-324", "1e16", "1e15", "1.5e-7",
               "1E2", "0.1", "0.0001", "0.00001", "1.0", "12345678901234567890.5", "123456789012345678901",
               "2.2250738585072014e-308", "0.30000000000000004", "1.7976931348623157e308"]
    texts += [number.encode("utf-8") for number in numbers]
    files = [b"\xff{}", b'{"a": "\xe4\xb8"}', b'{"a": "\xe4\xb8\xadx"}', b"\xed\xa0\x80", b"\xf0\x90\x80",
             b"\xf0\x80\x80\x80", b"\xe0\x80\x80", b"\xc0\xaf", b'{"x": 1}\r\n{', b'{\r  "a": 1,\r  "b": x}',
             b"\xf4\x90\x80\x80", b"\xf5", b"\xe4\xb8", b"ok\xc3"]
    floats = ["9999999999", " 9999999999 ", "soon", "inf", "-Infinity", "nan", "1_0", "1__0", "_1", "1_", ".5",
              "5.", ".", "1e5", "1e1_0", "0x10", "１２", "+3", "", " ", "1e", "e5", "-.5", "+inf",
              "\ufeff1.5", "\ufeffinf", "\u00ad1.5", "\u200b1.5", "\u200d1.5", "1\u0301.5"]
    errors = [[13, "/a/b"], [2, "/x/it's"], [21, "/a.tmp", "/a"], [17, "/café \"q\" 'r'"], [1]]

    def loaded(raw, as_file):
        try:
            value = json.loads(io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8").read() if as_file
                               else raw.decode("utf-8"))
        except ValueError as exc:
            return {"error": str(exc)}
        return {"dump": json.dumps(value, indent=2, ensure_ascii=False),
                "sorted": json.dumps(value, indent=2, sort_keys=True), "repr": repr(value), "str": str(value)}

    def floated(raw):
        try:
            return json.dumps(float(raw))
        except ValueError:
            return None

    ours = {"texts": [loaded(raw, False) for raw in texts], "files": [loaded(raw, True) for raw in files],
            "floats": [floated(raw) for raw in floats],
            "errors": [str(OSError(error[0], os.strerror(error[0]), *error[1:2],
                                   *([None] + error[2:] if len(error) > 2 else []))) for error in errors]}
    done = subprocess.run([native, "--debug-dump", "py-json"], capture_output=True, timeout=60, input=json.dumps(
        {"texts": [base64.b64encode(raw).decode("ascii") for raw in texts], "floats": floats, "errors": errors,
         "files": [base64.b64encode(raw).decode("ascii") for raw in files]}).encode("utf-8"))
    try:
        theirs = json.loads(done.stdout.decode("utf-8"))
    except ValueError:
        theirs = {}
    check("a JSON text, a file, a number and an OS error read as Python reads them (%d cases)"
          % sum(len(held) for held in ours.values()), ours == theirs,
          [(key, pair) for key in ours for pair in zip(ours[key], theirs.get(key) or [])
           if pair[0] != pair[1]][:2])


def check_native_live(env, state_dir, args):
    """The Swift engine through the real service: the signed hop, its own stand-in on
    the service's PATH, and one read held against this engine's."""
    print("== the Swift engine reaches the service")
    from lib import guard
    one_shot = dict(env, CUA_DAEMON_IDLE="0")

    def native(*argv):
        return subprocess.run([args.native] + list(argv), env=one_shot, timeout=180,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL)

    # A daemon of this engine would keep the service up, holding this engine's stand-in:
    # the service must start afresh to find the other one.
    run_cli(env, "--stop-daemon", timeout=30)
    service_idle()
    trace = os.path.join(state_dir, "appserver-shim.log")
    before = _line_count(trace)
    flight = native("--preflight")
    check("its preflight passes", flight.returncode == 0
          and b"app_server     reachable" in flight.stdout, flight.stdout[-300:])
    wrapper = _read(os.path.join(state_dir, "bin", "codex")) or b""
    check("the codex the service found was the Swift stand-in, and it was asked",
          wrapper.rstrip().endswith(b'/cua "$@"') and _line_count(trace) > before,
          "%d -> %d" % (before, _line_count(trace)))
    try:
        status = json.loads(native("--status").stdout.decode("utf-8"))
    except ValueError:
        status = {}
    shown = {key: status.get(key) for key in ("engine", "bridge", "appServerReachable")}
    check("it reports a running bridge and a reachable app-server",
          shown == {"engine": "native", "bridge": "running", "appServerReachable": True}, shown)
    if args.state:
        asked = json.dumps({"app": args.state, "disable_diff": True})
        ours = cli_payload(one_shot, "--call", "get_app_state", "--json", asked)
        try:
            theirs = json.loads(native("--call", "get_app_state", "--json", asked)
                                .stdout.decode("utf-8"))
        except ValueError:
            theirs = {}

        def tree(payload):  # the first block; a screenshot's address differs every time
            return str(((payload.get("content") or [{}])[0]).get("text") or "")

        differing = [pair for pair in zip(tree(ours).split("\n"), tree(theirs).split("\n"))
                     if pair[0] != pair[1]]
        check("both engines read the same state of %s" % args.state,
              ours.get("isError") is False and theirs.get("isError") is False
              and tree(ours) == tree(theirs), differing[:1] or (ours, theirs))
    try:
        again = json.loads(native("--debug-dump", "asked-again").stdout.decode("utf-8"))
    except ValueError:
        again = {}
    check("a start launchd did not act on is asked for again there too (up after %s s)"
          % again.get("seconds"), again.get("up") is True and again.get("askedAgain") == 1
          and again.get("seconds", 99) < 3, again)

    print("== the Swift engine as an MCP server: the checks this one was just held to")
    session = Session(env, args.timeout, program=[args.native])
    check_handshake(session)
    check_tools_list(session)
    check_status(session)
    check_list_apps(session)
    if args.state:
        check_app_state(session, args)
    if args.paste:
        check_paste(session, args)
    if args.type_app:
        check_type(session, args)
    check_frontmost_window(session, args)
    if args.focus:
        check_focus(session, args)
    check_policy_followed(session, env, args)
    session.close()
    check("told to stop, it leaves with the status a shell expects",
          session.proc.returncode == 128 + signal.SIGTERM, session.proc.returncode)

    PROGRAM[:] = [args.native]
    try:
        print("== the Swift engine's cli, one process per call")
        service_idle()
        took = cli_pace(one_shot)
        check("back-to-back calls each take under %.0f s" % CLI_CALL_LIMIT_S,
              max(took) < CLI_CALL_LIMIT_S, took)
        socket_path = os.path.join(state_dir, "daemon.sock")
        if len(socket_path.encode("utf-8")) <= SOCKET_PATH_MAX:
            print("== the Swift engine's cli, through its daemon")
            check_cli_daemon(dict(env, CUA_DAEMON_IDLE="120"), socket_path, args)
    finally:
        run_cli(env, "--stop-daemon", timeout=30)
        PROGRAM[:] = [LAUNCHER]
    check("it leaves nothing running", service_idle(), guard.service_pids())


# -- the Swift engine: the runtime -------------------------------------------
#
# Nothing here reads OpenAI's feed, downloads from a host that is not this machine,
# or looks at the runtime the user has: the feed is the text below, an archive is a
# zip of made-up files, HOME is a scratch folder. Nothing in it is signed by OpenAI,
# so no check of a signature can pass; what is compared is how each one refuses.

NATIVE_FEED_HOST = "https://example.invalid/codex-app-prod/"
NATIVE_FEED = """<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0" xmlns:sparkle="http://www.andymatuschak.org/xml-namespaces/sparkle"
     xmlns:dc="http://purl.org/dc/elements/1.1/">
  <channel>
    <title>Codex</title>
    <item>
      <title>26.1001.1</title>
      <sparkle:version>29000</sparkle:version>
      <pubDate>Thu, 01 Oct 2026 12:00:00 +0000</pubDate>
      <sparkle:minimumSystemVersion>13.0</sparkle:minimumSystemVersion>
      <sparkle:hardwareRequirements>arm64</sparkle:hardwareRequirements>
      <enclosure url="%(host)sChatGPT-darwin-arm64-26.1001.1.zip" length="511705088"
                 type="application/octet-stream" sparkle:edSignature="b2xk"/>
    </item>
    <item>
      <title>26.1120.50957</title>
      <sparkle:version>30866</sparkle:version>
      <pubDate>Fri, 20 Nov 2026 18:22:11 +0000</pubDate>
      <sparkle:minimumSystemVersion>14.0</sparkle:minimumSystemVersion>
      <sparkle:hardwareRequirements>ARM64</sparkle:hardwareRequirements>
      <enclosure url="%(host)sChatGPT-darwin-arm64-26.1120.50957.zip" length="662700032"
                 sparkle:edSignature="c2lnbmVk"/>
    </item>
    <item>
      <title>26.1201.7</title>
      <sparkle:version>31000</sparkle:version>
      <pubDate>Tue, 01 Dec 2026 09:00:00 -0800</pubDate>
      <enclosure url="%(host)sChatGPT-darwin-arm64-26.1201.7.zip" length="700000000"
                 sparkle:edSignature="bmV3"/>
    </item>
    <item>
      <title>26.1201.7</title>
      <sparkle:version>31001</sparkle:version>
      <pubDate>Tue, 01 Dec 2026 17:00:00 GMT</pubDate>
      <sparkle:hardwareRequirements>x64</sparkle:hardwareRequirements>
      <enclosure url="%(host)sChatGPT-darwin-x64-26.1201.7.zip" length="1048576"
                 sparkle:edSignature="eDY0"/>
    </item>
    <item>
      <title>26.0.0</title>
      <sparkle:version>1</sparkle:version>
      <pubDate>sometime</pubDate>
      <sparkle:hardwareRequirements>arm64</sparkle:hardwareRequirements>
      <enclosure url="%(host)sold.zip" length="5"/>
    </item>
    <item><title>no enclosure</title></item>
    <item><title>no address</title><enclosure length="5"/></item>
    <item xmlns:s="http://www.andymatuschak.org/xml-namespaces/sparkle"><title>
        26.900.1 </title><s:version>9</s:version>
      <enclosure url="%(host)sChatGPT-darwin-arm64-26.900.1.zip" length="lots" s:edSignature=""/></item>
    <item>
      <title><![CDATA[26.800.2 & "β"]]></title>
      <sparkle:version> 8 </sparkle:version>
      <pubDate>01 Sep 26 08:00 PDT</pubDate>
      <description>notes <b>in bold</b></description>
      <enclosure url="%(host)sChatGPT-darwin-arm64-26.800.2.zip?token=a&amp;b=c" length=" 12_345 "
                 dc:edSignature="not Sparkle's"/>
    </item>
    <group>
      <item>
        <title>26.700.3<!-- a remark -->.1</title>
        <version>7</version>
        <pubDate>Wed, 02 Sep 2026 00:00:00 +0530</pubDate>
        <sparkle:hardwareRequirements> x64 </sparkle:hardwareRequirements>
        <enclosure url="%(host)sinner.zip" length="-3" sparkle:edSignature="aW5uZXI="/>
      </item>
    </group>
    <item xmlns="urn:another"><title>another vocabulary</title><enclosure url="x"/></item>
  </channel>
</rss>
""" % {"host": NATIVE_FEED_HOST}
# Feeds that are not one, or hold nothing, or say it another way.
NATIVE_FEEDS = [
    b"", b"not xml", b"<rss><channel>", b"<rss/>", b"<rss/>trailing",
    b'<?xml version="1.0" encoding="iso-8859-1"?><rss><item><title>caf\xe9</title>'
    b'<enclosure url="u"/></item></rss>',
    b'<!DOCTYPE rss [<!ENTITY v "26.1">]><rss><item><title>&v;</title>'
    b'<enclosure url="u-arm64-"/></item></rss>',
    b'<rss><item><title>outer</title><enclosure url="o"/><item><title>inner</title>'
    b'<enclosure url="i"/></item></item></rss>',
    b'<item><title>the root itself</title><enclosure url="r"/></item>',
    b'<rss><item><title>a &amp; b &lt; &#233;</title><enclosure url="u?a=1&amp;b=2"/></item></rss>',
    b'<rss><item><title>a</title><x:version>1</x:version><enclosure url="u"/></item></rss>',
]
NATIVE_DATES = [
    "Fri, 20 Nov 2026 18:22:11 +0000", "Fri, 20 Nov 2026 18:22:11 GMT", "20 Nov 2026 10:22:11 -0800",
    "Fri,20 Nov 2026 18:22 +0130", "Friday, 20-Nov-26 18:22:11 GMT", "20 Nov 26 18:22:11 EST",
    "Nov 20 2026 18:22:11 +0000", "20 November 2026 18.22.11 +0000", "20 nov 2026 18.22 z",
    "Fri, 20 Nov 2026 18:22:11+0000", "20 Nov 2026 18:22:11 +0000 (UTC)", "Fri, 20 Nov 2026 18:22:11",
    "Fri, 17 Jul 2026 12:00:00 -0000", "Fri, 17 Jul 2026 12:00:00 XYZ", "Fri, 20 Nov 2026 18:22:11 +2500",
    "Fri, 20 Nov 2026 18:22:11 -2359", "31 Feb 2026 00:00:00 GMT", "29 Feb 2024 23:59:59 Z",
    "29 Feb 2026 23:59:59 Z", "01 Jan 1970 00:00:00 UT", "31 Dec 1969 23:59:59 +0000",
    "01 Jan 69 00:00:00 GMT", "01 Jan 68 00:00:00 GMT", "1 Jan 0001 00:00:00 GMT",
    "31 Dec 9999 23:59:59 GMT", "1 Jan 10000 00:00:00 GMT", "sometime", "", "20 Nov 2026",
    "Fri, 20 Nov 2026 25:00:00 GMT", "Fri, 20 Nov 2026 18:60:00 GMT", "Fri, 20 Nov 2026 18:22:60 GMT",
    "2026-11-20T18:22:11Z", "Fri, 0 Nov 2026 18:22:11 GMT", "Fri, 20 Nov, 2026, 18:22:11, GMT",
    "20 Nov 2026 1_8:22:11 GMT", "20 Nov 2026 18:22:11:00 GMT", "Fri 20 Nov 2026 18:22:11 PDT",
]
NATIVE_PATHS = [
    "", ".", "..", "/", "//", "///", "//a//b/", "/a/./b/../c", "a/b/../../..", "../x", "/..", "/a/b/",
    "~", "~/x/../y", "/tmp/x y/é", "a'b", 'a"b', "a'\"b", "tab\there", "line\nbreak", "back\\slash",
    " 42 ", "+7", "-1_000", "1__0", "_1", "0x10", "12abc", "4.5", "- 3", "\x7f",
]
NATIVE_BASE64 = [
    "QUJD", "QUI=", "QQ==", "QU JD\n", "QUJ", "Q", "QQ=", "=QQ==", "Q=Q=", "QUJD====",
    "QU=JD", "", "!!!!", "QUJDRA", "QUJDRA=", "QUJDRA==", "QUJDé", "Q-_U",
    "mNfr1v9t63BfgDtlw4C8lRvSY6uMggIXABDOCi3tS6k=",
] + (["QQ==QUJD"] if PYTHON_39 else [])  # later: more after the padding is an error
# RFC 8032, section 7.1: (seed, public key, message, signature).
RFC8032 = [
    ("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
     "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a", "",
     "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46b"
     "d25bf5f0595bbe24655141438e7a100b"),
    ("4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
     "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c", "72",
     "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e458f3613d0f11d8c"
     "387b2eaeb4302aeeb00d291612bb0c00"),
    ("c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7",
     "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025", "af82",
     "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac18ff9b538d16f290ae67f760984dc659"
     "4a7c15e9716ed28dc027beceea1ec40a"),
]
NATIVE_ARCHIVE = "ChatGPT-darwin-arm64-26.1120.50957.zip"


def _first_difference(ours, theirs):
    """The first pair that differs, to show why two lists are not the same."""
    if not isinstance(ours, list) or not isinstance(theirs, list):
        return (ours, theirs)
    for pair in zip(ours, theirs):
        if pair[0] != pair[1]:
            return pair
    return (len(ours), len(theirs))


def _vendor_step(vendor_fetch, step):
    """What a step of lib.vendor_fetch gave, logged, and stopped with, in the shape the
    Swift engine's dumps report theirs. `step` is handed the log to pass on."""
    import contextlib
    import io
    logged, complaint, keep = [], io.StringIO(), vendor_fetch.log
    vendor_fetch.log = lambda *parts: logged.append(" ".join(str(part) for part in parts))
    try:
        with contextlib.redirect_stderr(complaint):
            result = step(logged.append)
    except SystemExit:
        result = {"died": complaint.getvalue()[:-1]}
    finally:
        vendor_fetch.log = keep
    return dict(result, log=logged)


def _vendor_feed(vendor_fetch, argv, payload, dest=None):
    """`fetch-vendor ARGV` against a feed handed in: what it printed, logged, died of."""
    import contextlib
    import io
    printed, keep = io.StringIO(), vendor_fetch.fetch_bytes
    vendor_fetch.fetch_bytes = lambda url, timeout=60: payload

    def step(_):
        with contextlib.redirect_stdout(printed):
            vendor_fetch.main(list(argv), default_dest=dest)
        return {"out": printed.getvalue()[:-1]}

    try:
        return _vendor_step(vendor_fetch, step)
    finally:
        vendor_fetch.fetch_bytes = keep


def _put(path, text, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.chmod(path, mode)


def _fake_service(bundle, version="1.2.3"):
    """A service bundle as far as its files go. It is not OpenAI's and not signed."""
    import plistlib
    os.makedirs(os.path.join(bundle, "Contents"))
    with open(os.path.join(bundle, "Contents", "Info.plist"), "wb") as fh:
        plistlib.dump({"CFBundleIdentifier": "com.openai.sky.CUAService",
                       "CFBundleName": "Codex Computer Use",
                       "CFBundleShortVersionString": version, "CFBundleVersion": "7"}, fh)
    _put(os.path.join(bundle, "Contents", "MacOS", "SkyComputerUseService"), "#!/bin/sh\nexit 0\n", 0o755)
    _put(os.path.join(bundle, "Contents", "Resources", "note.txt"), "a resource\n")


def _fake_tree(tree, mark, node=True):
    """A runtime tree: the service bundle, the two binaries, and a mark to know it by."""
    _fake_service(os.path.join(tree, "Codex Computer Use.app"))
    _put(os.path.join(tree, "bin", "node_repl"), "#!/bin/sh\necho repl %s\n" % mark, 0o755)
    if node:
        _put(os.path.join(tree, "bin", "node"), "#!/bin/sh\necho node %s\n" % mark, 0o700)
    _put(os.path.join(tree, "mark"), mark)


def _fake_codex(app, info=None, node=True):
    """The Codex app as the feed ships it and as it sits in /Applications."""
    import plistlib
    held = {"CFBundleIdentifier": "com.openai.codex", "CFBundleShortVersionString": "26.1120.50957",
            "CFBundleVersion": "30866"}
    held.update(info or {})
    os.makedirs(os.path.join(app, "Contents"))
    with open(os.path.join(app, "Contents", "Info.plist"), "wb") as fh:
        plistlib.dump({key: value for key, value in held.items() if value is not None}, fh)
    _put(os.path.join(app, "Contents", "MacOS", "ChatGPT"), "the app itself\n", 0o755)
    runtime = os.path.join(app, "Contents", "Resources", "cua_node")
    _put(os.path.join(runtime, "bin", "node_repl"), "#!/bin/sh\necho repl\n", 0o755)
    if node:
        _put(os.path.join(runtime, "bin", "node"), "#!/bin/sh\necho node\n", 0o755)
    _put(os.path.join(runtime, "bin", "extra"), "not part of the runtime\n")
    _put(os.path.join(runtime, "lib", "node_modules", "other", "index.js"), "// nor is this\n")
    _fake_service(os.path.join(runtime, "lib", "node_modules", "@oai", "sky", "Codex Computer Use.app"))


def _zipped(folder, archive):
    """`folder` and everything in it as a zip, under the folder's own name."""
    import zipfile
    os.makedirs(os.path.dirname(archive), exist_ok=True)
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as held:
        for place, folders, names in os.walk(folder):
            for name in sorted(folders + names):
                path = os.path.join(place, name)
                held.write(path, os.path.relpath(path, os.path.dirname(folder)))
    return archive


def _listing(root):
    """Every file under a folder: its path from there, whether it runs, what it holds."""
    import hashlib
    found = {}
    for place, _, names in os.walk(root):
        for name in names:
            path = os.path.join(place, name)
            found[os.path.relpath(path, root)] = (
                os.access(path, os.X_OK), hashlib.sha1(_read(path) or b"").hexdigest())
    return found


def _ed25519_sign(vendor_fetch, seed, message):
    """(public key, signature) of `message` under the key `seed` stands for: RFC 8032's
    signing, done with the engine's own curve arithmetic. Only tests sign."""
    import hashlib
    digest = hashlib.sha512(seed).digest()
    scalar = (int.from_bytes(digest[:32], "little") & ((1 << 254) - 8)) | (1 << 254)

    def encoded(point):
        return (point[1] | ((point[0] & 1) << 255)).to_bytes(32, "little")

    public = encoded(vendor_fetch._scalarmult(vendor_fetch._B, scalar))
    nonce = int.from_bytes(hashlib.sha512(digest[32:] + message).digest(), "little") % vendor_fetch._Q
    commitment = encoded(vendor_fetch._scalarmult(vendor_fetch._B, nonce))
    challenge = int.from_bytes(hashlib.sha512(commitment + public + message).digest(),
                               "little") % vendor_fetch._Q
    return public, commitment + ((nonce + challenge * scalar) % vendor_fetch._Q).to_bytes(32, "little")


def check_native_vendor(native, run, dumped, source, work):
    """The runtime: what the feed offers, which build is taken, whether an archive is
    OpenAI's, what is taken out of it, and how a tree is put in place and put back."""
    print("== the Swift engine agrees with this one on the runtime (offline)")
    try:
        from lib import config, guard, vendor_fetch
    except Exception as exc:
        check("lib.vendor_fetch imports", False, exc)
        return
    names = ("HOME", "CODEX_APP_PATH", "CUA_FETCH_ARCHIVE_DIR")
    kept, tree = {name: os.environ.get(name) for name in names}, config.VENDOR_HOME_TREE
    # A HOME of its own, for this engine's functions and for every program started
    # from here: the runtime the user has is never looked at, let alone replaced.
    home = os.path.join(work, "vendor-home")
    os.makedirs(home)
    os.environ.update(HOME=home, CODEX_APP_PATH=os.path.join(work, "installed", "ChatGPT.app"))
    os.environ.pop("CUA_FETCH_ARCHIVE_DIR", None)
    config.VENDOR_HOME_TREE = os.path.join(home, ".codex-computer-use", "vendor", "macos")
    try:
        # The Codex app "installed on this Mac", for both: the one in /Applications,
        # if there is one, is never the first that has what is looked for.
        _fake_codex(os.environ["CODEX_APP_PATH"])
        check_native_vendor_words(native, dumped, source, config, guard, vendor_fetch, work)
        check_native_vendor_feed(run, dumped, source, vendor_fetch, work)
        check_native_vendor_signature(dumped, vendor_fetch, work)
        archive = check_native_vendor_archive(dumped, vendor_fetch, work)
        check_native_vendor_pipeline(run, dumped, vendor_fetch, work, archive)
        check_native_vendor_download(dumped, vendor_fetch, work, archive)
        check_native_vendor_trees(native, run, dumped, config, vendor_fetch, work)
        check_native_vendor_report(native, run, dumped, source, config, guard, vendor_fetch, work)
    finally:
        config.VENDOR_HOME_TREE = tree
        for name, value in kept.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def check_native_vendor_words(native, dumped, source, config, guard, vendor_fetch, work):
    """The constants, and the way paths, numbers, dates and base64 are read."""
    import base64
    import platform
    import shlex

    def constants():
        newest = sorted((entry["version"] for entry in vendor_fetch.VERIFIED_VERSIONS),
                        key=lambda v: [int(p) for p in v.split(".") if p.isdigit()], reverse=True)
        try:
            guard._require_node_repl()
            missing = "(a runtime is installed)"
        except SystemExit as exc:
            missing = str(exc)
        return {
            "feed": vendor_fetch.FEED_URL, "pubkey": vendor_fetch.SPARKLE_PUBKEY_B64,
            "team": vendor_fetch.EXPECTED_TEAM_ID, "appName": vendor_fetch.FEED_APP_NAME,
            "bundleID": vendor_fetch.EXPECTED_BUNDLE_ID,
            "serviceIdentifier": vendor_fetch.SERVICE_IDENTIFIER,
            "serviceName": vendor_fetch.SERVICE_NAME, "cuaRel": vendor_fetch.CUA_REL,
            "serviceRel": vendor_fetch.SERVICE_REL, "namespace": vendor_fetch.SPARKLE_NS,
            "userAgent": vendor_fetch.USER_AGENT, "chunk": vendor_fetch.CHUNK,
            "previousSuffix": vendor_fetch.PREVIOUS_SUFFIX,
            "stagingSuffix": vendor_fetch.STAGING_SUFFIX,
            "codesign": vendor_fetch.CODESIGN, "unzip": vendor_fetch.UNZIP, "ditto": vendor_fetch.DITTO,
            "verified": vendor_fetch.VERIFIED_VERSIONS, "verifiedNewestFirst": newest,
            "arch": vendor_fetch.feed_arch(), "machine": platform.machine(),
            "tempDir": tempfile.gettempdir(), "archiveDir": vendor_fetch.target_dir_for_archive(),
            "home": config.VENDOR_HOME_TREE, "entry": "<entry>",
            "hint": guard.fetch_vendor_hint().replace(guard.fetch_entry(), "<entry>"),
            "missing": missing.replace(guard.fetch_entry(), "<entry>"),
            "startHint": guard.fetch_vendor_hint().replace(guard.fetch_entry(), "<entry>"),
        }

    def theirs(env=None):
        _, said = dumped("vendor-constants", env=env)
        said = said or {}
        entry = said.get("entry") or "(no entry)"
        return dict({key: value.replace(entry, "<entry>") if isinstance(value, str) else value
                     for key, value in said.items()}, entry="<entry>"), entry

    ours, (said, entry) = constants(), theirs()
    named = shlex.split(entry)
    check("the feed, the pinned key, the team, the layout and the hints are the same",
          said == ours and len(named) == 1 and os.path.samefile(named[0], native),
          {key: (ours[key], said.get(key)) for key in ours if said.get(key) != ours[key]} or entry)
    check("runtime tools use absolute /usr/bin paths and hints name no removed flags or fallbacks",
          ours["codesign"] == "/usr/bin/codesign" and ours["unzip"] == "/usr/bin/unzip"
          and ours["ditto"] == "/usr/bin/ditto"
          and all(stale not in ours["hint"] and stale not in ours["missing"]
                  for stale in ("fall back to Codex", "--resume", "tools/fetch-vendor.py",
                                "--from-app", "--zip", "CODEX_CLI")),
          (ours["codesign"], ours["unzip"], ours["ditto"], ours["hint"]))
    kept = os.path.join(work, "kept archives")
    os.environ["CUA_FETCH_ARCHIVE_DIR"] = kept
    try:
        check("archives are kept where CUA_FETCH_ARCHIVE_DIR says, else under the temporary folder",
              theirs()[0].get("archiveDir") == vendor_fetch.target_dir_for_archive() == kept
              and ours["archiveDir"] != kept)
    finally:
        del os.environ["CUA_FETCH_ARCHIVE_DIR"]

    os.makedirs(os.path.join(work, "real", "inner"))
    os.symlink("real", os.path.join(work, "link"))
    os.symlink("loop-b", os.path.join(work, "loop-a"))
    os.symlink("loop-a", os.path.join(work, "loop-b"))
    paths = NATIVE_PATHS + [os.path.join(work, tail) for tail in (
        "link/inner/../inner", "link/missing/x/..", "real/../link/", "loop-a/x", "nothing/../link")]

    def spelled(path):
        try:
            number = int(path)
        except ValueError:
            number = None
        return {"normpath": os.path.normpath(path), "abspath": os.path.abspath(path),
                "realpath": os.path.realpath(path), "previous": vendor_fetch.previous_tree(path),
                "basename": os.path.basename(path), "dirname": os.path.dirname(path),
                "repr": repr(path), "int": number}

    _, said = dumped("vendor-paths", paths)
    check("a path is spelled and resolved the same, and a value quoted the same (%d paths)" % len(paths),
          said == [spelled(path) for path in paths],
          _first_difference([spelled(path) for path in paths], said))

    _, said = dumped("vendor-dates", NATIVE_DATES)
    ours = [source._epoch(date) for date in NATIVE_DATES]
    check("a date in the feed is the same moment to both, and the same ones are no date (%d, %d none)"
          % (len(ours), ours.count(None)), said == ours and 5 < ours.count(None) < len(ours) - 5,
          [triple for triple in zip(NATIVE_DATES, ours, said or []) if triple[1] != triple[2]][:3])

    def decoded(text):
        try:
            return base64.b64decode(text).hex()
        except ValueError:
            return None

    _, said = dumped("vendor-base64", NATIVE_BASE64)
    check("base64 is read the same, strays and bad padding included",
          said == [decoded(text) for text in NATIVE_BASE64],
          [triple for triple in zip(NATIVE_BASE64, map(decoded, NATIVE_BASE64), said or [])
           if triple[1] != triple[2]][:3])


def check_native_vendor_feed(run, dumped, source, vendor_fetch, work):
    """The appcast: what it holds, which build is picked, what --vendor-list and
    --dry-run print. The feed is the text above; neither engine reads the real one."""
    import copy
    import xml.etree.ElementTree as ET
    feed = NATIVE_FEED.encode("utf-8")

    def parsed(payload):
        said = run("--debug-dump", "vendor-appcast", sent=payload)
        try:
            return json.loads(said.stdout.decode("utf-8")).get("releases")
        except ValueError:
            return "(nothing printed)"

    def ours(payload):
        try:
            return vendor_fetch.parse_appcast(payload)
        except ET.ParseError:
            return None

    releases = ours(feed)
    check("the feed is read the same: %d builds, newest first, the undated last" % len(releases),
          parsed(feed) == releases and len(releases) == 8
          and [r["build"] for r in releases[:2]] == ["31000", "31001"],
          _first_difference(releases, parsed(feed)))
    differing = [payload for payload in NATIVE_FEEDS if parsed(payload) != ours(payload)]
    check("what is not a feed is not one to either, and odd ones read the same (%d, %d refused)"
          % (len(NATIVE_FEEDS), [ours(payload) for payload in NATIVE_FEEDS].count(None)),
          not differing, [(payload, ours(payload), parsed(payload)) for payload in differing[:1]])

    wanted = [("arm64", None, False), ("arm64", None, True), ("x64", None, True), ("x64", None, False),
              ("ARM64", None, False), ("riscv", None, False), ("arm64", "26.1001.1", False),
              ("arm64", "29000", False), ("arm64", "nope", False), ("arm64", "it's", False),
              ("arm64", 'say "x"', False), ("arm64", "", True), ("arm64", "26.1201.7", True),
              ("x64", "30866", False), ("", None, True)]
    differing = []
    for pool in (releases, releases[2:], [r for r in releases if r["build"] != "30866"], []):
        for arch, version, latest in wanted:
            mine = _vendor_step(vendor_fetch, lambda _: {"release": vendor_fetch.select_release(
                copy.deepcopy(pool), arch, want_version=version, want_latest=latest)})
            mine["matches"] = [vendor_fetch.arch_matches(release, arch) for release in pool]
            _, said = dumped("vendor-select", {"releases": pool, "arch": arch, "version": version,
                                               "latest": latest})
            if mine != said:
                differing.append((arch, version, latest, mine, said))
    check("the same build is picked, or refused in the same words: verified, newest, by version, "
          "by build number (%d cases)" % (4 * len(wanted)), not differing, differing[:1])

    dest, archives = os.path.join(work, "planned"), os.path.join(work, "plan archives")
    place = ["--dest", dest, "--archive-dir", archives]
    runs = [["--list"], ["--list", "--arch", "x64"], ["--list", "--arch", "riscv"], ["--list", "--dry-run"],
            place + ["--dry-run"], place + ["--dry-run", "--arch", "arm64"],
            place + ["--dry-run", "--arch", "arm64", "--latest"],
            place + ["--dry-run", "--arch", "x64", "--latest"], place + ["--dry-run", "--arch", "x64"],
            place + ["--dry-run", "--arch", "arm64", "--version", "29000"],
            place + ["--dry-run", "--arch", "arm64", "--version=26.900.1", "--force", "--resume"],
            place + ["--dry-run", "--arch", "arm64", "--version", "nope"],
            place + ["--dry-run", "--latest", "--verified"],
            place + ["--dry-run", "--verified", "--version", "29000", "--latest"],
            place + ["--dry-run", "--arch", "riscv"],
            ["--dry-run", "--arch", "arm64", "--dest", "~/somewhere/../else/"],
            ["--dry-run", "--arch", "arm64", "--dest", "a folder/./here", "--archive-dir", "kept/"],
            ["--dry-run", "--arch", "arm64"]]
    differing = []
    for argv in runs:
        mine = _vendor_feed(vendor_fetch, argv, feed, dest=os.path.join(work, "by default"))
        _, said = dumped("vendor-feed", {"argv": argv, "appcast": NATIVE_FEED,
                                         "dest": os.path.join(work, "by default")})
        if mine != said:
            differing.append((argv, mine, said))
    check("--vendor-list and --dry-run print the same, byte for byte, and say the same on the way "
          "(%d runs)" % len(runs), not differing and not os.path.exists(dest)
          and not os.path.exists(archives), differing[:1])
    empty = _vendor_feed(vendor_fetch, ["--list"], b"<rss><channel/></rss>")
    broken = _vendor_feed(vendor_fetch, ["--list"], b"<rss>")
    _, said = dumped("vendor-feed", {"argv": ["--list"], "appcast": "<rss><channel/></rss>"})
    _, unread = dumped("vendor-feed", {"argv": ["--list"], "appcast": "<rss>"})
    lead = "fetch-vendor: could not read the appcast: "
    tail = "\n  If the Codex desktop app is already installed, copy its runtime with --install-vendor."
    # Why it is not XML is the parser's to say, and the two have different parsers.
    check("a feed with nothing in it, and one that cannot be read, stop both in the same words",
          said == empty and "contained no releases" in empty.get("died", "")
          and all(end["died"].startswith(lead) and end["died"].endswith(tail) and end["log"] == empty["log"]
                  and "--zip" not in end["died"] and "--from-app" not in end["died"]
                  for end in (broken, unread or {"died": "", "log": []})), (empty, said, broken, unread))
    no_arch = _vendor_step(vendor_fetch, lambda _: {"release": vendor_fetch.select_release(releases, "riscv")})
    no_verified = _vendor_step(vendor_fetch, lambda _: {"release": vendor_fetch.select_release(
        [r for r in releases if r["build"] != "30866"], "arm64")})
    check("feed refusal hints name only real CLI flags (no --from-app, --arch, --latest, --list)",
          all(stale not in no_arch["died"] for stale in ("--from-app", "--arch"))
          and "--install-vendor" in no_arch["died"]
          and all(stale not in no_verified["died"] for stale in ("--latest", "--list"))
          and "--fetch-vendor latest" in no_verified["died"]
          and "--vendor-list" in no_verified["died"], (no_arch["died"], no_verified["died"]))

    def offered(payload, text):
        keep = vendor_fetch.fetch_bytes
        vendor_fetch.fetch_bytes = lambda url, timeout=60: payload
        try:
            mine = source._manage_vendor_feed()
        except ValueError as exc:
            mine = {"error": str(exc)}
        finally:
            vendor_fetch.fetch_bytes = keep
        return mine, dumped("vendor-feed-report", {"appcast": text})[1]

    mine, said = offered(feed, NATIVE_FEED)
    check("--manage vendor-feed offers the same builds for this Mac (%d of them)" % len(mine["releases"]),
          mine == said and mine["releases"], (mine, said))
    mine, said = offered(b"<rss>", "<rss>")
    lead = "could not read %s: " % vendor_fetch.FEED_URL
    check("or says the same way that the feed cannot be read",
          mine["error"].startswith(lead) and str((said or {}).get("error")).startswith(lead), (mine, said))


def check_native_vendor_signature(dumped, vendor_fetch, work):
    """The Ed25519 check itself, on the same key, signature and file for both, and the
    one way an archive is accepted: against the pinned key."""
    import base64
    folder = os.path.join(work, "signed")
    os.makedirs(folder)

    def written(name, data):
        with open(os.path.join(folder, name), "wb") as fh:
            fh.write(data)
        return os.path.join(folder, name)

    def b64(data):
        return base64.b64encode(data).decode("ascii")

    cases = []
    for number, (seed, public, message, signature) in enumerate(RFC8032):
        made = _ed25519_sign(vendor_fetch, bytes.fromhex(seed), bytes.fromhex(message))
        check("RFC 8032 test %d: this engine's arithmetic signs it as the RFC does" % (number + 1),
              made == (bytes.fromhex(public), bytes.fromhex(signature)))
        cases.append(("RFC 8032 test %d" % (number + 1), b64(bytes.fromhex(public)),
                      b64(bytes.fromhex(signature)),
                      written("rfc-%d" % number, bytes.fromhex(message)), True))
    # A key pair of this run's own, and a file longer than one read of it.
    content = bytes(range(256)) * 10000 + os.urandom(77)
    archive = written(NATIVE_ARCHIVE, content)
    public, signature = _ed25519_sign(vendor_fetch, os.urandom(32), content)
    other, _ = _ed25519_sign(vendor_fetch, os.urandom(32), b"")
    order = int.from_bytes(signature[32:], "little") + vendor_fetch._Q
    off_curve = next(y.to_bytes(32, "little") for y in range(2, 99)
                     if not vendor_fetch._isoncurve((vendor_fetch._xrecover(y), y)))
    flipped = bytearray(signature)
    flipped[40] ^= 1
    changed = bytearray(content)
    changed[len(content) // 2] ^= 1
    cases += [
        ("a file of 2.5 MB under a key made here", b64(public), b64(signature), archive, True),
        ("one byte of the file changed", b64(public), b64(signature),
         written("changed", bytes(changed)), False),
        ("one byte added to the file", b64(public), b64(signature),
         written("longer", content + b"x"), False),
        ("one bit of the signature changed", b64(public), b64(bytes(flipped)), archive, False),
        ("a signature a byte short", b64(public), b64(signature[:63]), archive, False),
        ("a signature a byte long", b64(public), b64(signature + b"\0"), archive, False),
        ("another key's signature", b64(other), b64(signature), archive, False),
        ("the s half pushed past the group order", b64(public),
         b64(signature[:32] + order.to_bytes(32, "little")), archive, False),
        ("a key that is not a point on the curve", b64(off_curve), b64(signature), archive, False),
        ("a key a byte short", b64(public[:31]), b64(signature), archive, False),
        ("a key a byte long", b64(public + b"\0"), b64(signature), archive, False),
        ("no key", "", b64(signature), archive, False),
        ("line breaks inside the base64", b64(public), "\n".join(
            b64(signature)[at:at + 20] for at in range(0, 88, 20)) + "\n", archive, True),
        ("a signature that is not base64", b64(public), "***", archive, False),
        ("a signature with its padding cut off", b64(public), b64(signature)[:-2], archive, False),
        ("no signature", b64(public), "", archive, False),
        ("the pinned key, somebody else's signature", vendor_fetch.SPARKLE_PUBKEY_B64,
         b64(signature), archive, False),
        ("a file that is not there", b64(public), b64(signature), os.path.join(folder, "missing"), False),
    ]
    differing = []
    for label, key, encoded, path, expected in cases:
        logged = []
        try:
            valid = vendor_fetch.ed25519_verify_file(base64.b64decode(key), encoded, path, logged.append)
        except (ValueError, OSError):  # this engine raises where the other says no
            valid = False
        _, said = dumped("vendor-ed25519", {"key": key, "signature": encoded, "path": path})
        if said != {"valid": valid, "log": logged} or valid is not expected:
            differing.append((label, valid, logged, said))
    check("an Ed25519 signature is judged the same by this engine's arithmetic and by CryptoKit "
          "(%d cases, %d valid)" % (len(cases), sum(case[4] for case in cases)),
          not differing, differing[:2])

    entry = {"version": "26.1120.50957", "url": NATIVE_FEED_HOST + NATIVE_ARCHIVE, "length": len(content)}
    differing = []
    for label, encoded in (("no signature", ""), ("valid, but under a key made here", b64(signature)),
                           ("not a signature", "c2lnbmVk"), ("not base64", "***")):
        release = dict(entry, ed_signature=encoded)
        try:
            mine = _vendor_step(vendor_fetch, lambda _: {
                "signature": vendor_fetch.authenticate_archive(release, archive)})
        except ValueError:
            mine = None  # a signature that is not base64 is a traceback here, a refusal there
        _, said = dumped("vendor-authenticate", {"release": release, "archive": archive})
        refused = "died" in (said or {}) and "signature" not in said
        if not refused or (mine is not None and mine != said):
            differing.append((label, mine, said))
    check("an archive is accepted against the pinned key and no other: unsigned, or signed by "
          "anybody else, it is refused in the same words", not differing, differing[:1])


def check_native_vendor_archive(dumped, vendor_fetch, work):
    """What is taken out of an archive, and what is made of the app inside it. Returns
    an archive of a made-up Codex app for the checks that follow."""
    import re
    import zipfile
    built = os.path.join(work, "built")
    _fake_codex(os.path.join(built, "ChatGPT.app"))
    archive = _zipped(os.path.join(built, "ChatGPT.app"), os.path.join(work, "shipped", NATIVE_ARCHIVE))
    _put(os.path.join(built, "README"), "no app here\n")
    appless = os.path.join(work, "shipped", "appless.zip")
    with zipfile.ZipFile(appless, "w") as held:
        held.write(os.path.join(built, "README"), "README")
    _put(os.path.join(work, "shipped", "not.zip"), "this is not an archive")

    differing, taken = [], None
    for name in (NATIVE_ARCHIVE, "appless.zip", "not.zip", "missing.zip"):
        path, ends = os.path.join(work, "shipped", name), []
        for engine in ("python", "native"):
            workdir = os.path.join(work, "unpacked", engine, name)
            os.makedirs(workdir)
            if engine == "python":
                end = _vendor_step(vendor_fetch, lambda log: {
                    "app": vendor_fetch.extract_from_zip(path, workdir, log)})
            else:
                _, end = dumped("vendor-extract", {"archive": path, "workdir": workdir})
                (end or {}).pop("files", None)
            end = json.loads(json.dumps(end or {}).replace(workdir, "<workdir>"))
            ends.append((end, sorted(_listing(workdir))))
        if ends[0] != ends[1]:
            differing.append((name, ends))
        taken = ends[0][1] if name == NATIVE_ARCHIVE else taken
    check("the same %d files are taken out of an archive, and the same is said of what is not one"
          % len(taken), not differing and len(taken) == 6
          and not [name for name in taken if "extra" in name or "other" in name or "MacOS/ChatGPT" in name],
          differing[:1] or taken)

    apps = {"codex": {}, "another app": {"CFBundleIdentifier": "com.openai.chat"},
            "no version": {"CFBundleShortVersionString": None},
            "numbers": {"CFBundleVersion": 30866, "CFBundleShortVersionString": 26.5},
            "an odd identifier": {"CFBundleIdentifier": 5}}
    for name, info in apps.items():
        _fake_codex(os.path.join(work, "apps", name, "ChatGPT.app"), info)
    os.makedirs(os.path.join(work, "apps", "empty", "ChatGPT.app"))
    releases = [{"version": "26.1120.50957"}, {"version": "9.9"}, {"version": "(local archive)"},
                {"version": ""}]
    differing = []
    for name in list(apps) + ["empty"]:
        for release in releases:
            app = os.path.join(work, "apps", name, "ChatGPT.app")
            mine = _vendor_step(vendor_fetch, lambda _: {"app": vendor_fetch.check_source_app(app, release)})
            _, said = dumped("vendor-source-app", {"app": app, "release": release})
            if mine != said:
                differing.append((name, release, mine, said))
    check("the app in an archive must be Codex, in the version the feed promised: the same ones "
          "pass and the same are refused (%d cases)" % (len(releases) * (len(apps) + 1)),
          not differing, differing[:1])

    def staged(end):
        """An end with the folder it worked in, which is named by chance, taken out."""
        text = json.dumps(end or {})
        folders = set(re.findall(r"fetch-vendor-[A-Za-z0-9_]+", text))
        end = json.loads(re.sub(r"fetch-vendor-[A-Za-z0-9_]+", "fetch-vendor-X", text))
        end.pop("workdir", None)
        return end, [name for name in folders if os.path.exists(os.path.join(tempfile.gettempdir(), name))]

    release = {"version": "26.1120.50957", "url": NATIVE_FEED_HOST + NATIVE_ARCHIVE}
    destination = os.path.join(work, "staged")
    mine, left = staged(_vendor_step(vendor_fetch, lambda _: {
        "installed": vendor_fetch.stage_and_install(release, archive, destination)}))
    said, left_there = staged(dumped("vendor-staged", {"archive": archive, "release": release})[1])
    check("an unpacked app whose pieces are not signed by OpenAI is refused by both before anything "
          "is copied, and the folder it was unpacked in is gone",
          mine == said and mine["died"].startswith("fetch-vendor: code signature verification failed:\n  - ")
          and mine["died"].count("\n  - ") == 4 and not os.path.exists(destination)
          and not left + left_there, (mine, said, left, left_there))
    return archive


def check_native_vendor_pipeline(run, dumped, vendor_fetch, work, archive):
    """From a feed entry to the signature check, where it ends for anything that is not
    OpenAI's: both engines stop at the same step and leave the same things behind."""
    import base64
    content = _read(archive)
    _, signature = _ed25519_sign(vendor_fetch, os.urandom(32), content)
    address = "file://" + archive

    def feed(encoded):
        return ('<rss xmlns:sparkle="%s"><channel><item><title>26.1120.50957</title>'
                '<sparkle:version>30866</sparkle:version><pubDate>Fri, 20 Nov 2026 18:22:11 +0000</pubDate>'
                '<sparkle:hardwareRequirements>arm64</sparkle:hardwareRequirements>'
                '<enclosure url="%s" length="%d" %s/></item></channel></rss>'
                % (vendor_fetch.SPARKLE_NS, address, len(content),
                   'sparkle:edSignature="%s"' % encoded if encoded is not None else ""))

    def fetched(encoded, *more):
        """Both engines, each with a destination and an archive folder of its own."""
        ends = []
        for engine in ("python", "native"):
            dest, kept = os.path.join(work, "fetched", engine), os.path.join(work, "downloads", engine)
            argv = ["--arch", "arm64", "--dest", dest, "--archive-dir", kept] + list(more)
            if engine == "python":
                end = _vendor_feed(vendor_fetch, argv, feed(encoded).encode("utf-8"))
            else:
                _, end = dumped("vendor-feed", {"argv": argv, "appcast": feed(encoded)})
            text = json.dumps(end or {}).replace(dest, "<dest>").replace(kept, "<archives>")
            ends.append((json.loads(text), _listing(dest), sorted(os.listdir(kept))))
        return ends

    valid = base64.b64encode(signature).decode("ascii")
    first = fetched(valid)
    check("a download whose signature is not OpenAI's ends at the signature for both: the archive "
          "is kept, nothing is unpacked or installed",
          first[0] == first[1] and "Ed25519 verification FAILED" in first[0][0].get("died", "")
          and first[0][1] == {} and first[0][2] == [NATIVE_ARCHIVE]
          and "downloaded 0 MB to <archives>/%s" % NATIVE_ARCHIVE in first[0][0]["log"]
          and first[0][0]["log"][-1] == "verifying Ed25519 signature", first)
    again = fetched(valid)
    check("an archive already downloaded is used again by both, and checked again",
          again[0] == again[1] and "reusing <archives>/%s" % NATIVE_ARCHIVE in again[0][0]["log"]
          and again[0][0]["died"] == first[0][0]["died"], again)
    bare, absent, short = fetched(""), fetched(None), fetched("c2lnbmVk")
    check("an entry with no signature, or with one that is none, gets no further with either",
          bare[0] == bare[1] and absent[0] == absent[1] and short[0] == short[1]
          and "carries no edSignature" in bare[0][0]["died"] and bare[0][0]["died"] == absent[0][0]["died"]
          and "Ed25519 verification FAILED" in short[0][0]["died"] and bare[0][1] == {},
          (bare, absent, short))
    for engine in ("python", "native"):
        _fake_tree(os.path.join(work, "fetched", engine), "mine")
    held, forced = fetched(valid), fetched(valid, "--force")
    check("a runtime that is there is replaced only with --force, and survives a download that is refused",
          held[0] == held[1] and forced[0] == forced[1]
          and held[0][0]["died"] == "fetch-vendor: <dest>/Codex Computer Use.app already exists; "
                                    "pass --force to replace it"
          and not [line for line in held[0][0]["log"] if line.startswith("hashing")]
          and "Ed25519 verification FAILED" in forced[0][0]["died"]
          and forced[0][1] == held[0][1] and "mark" in forced[0][1]
          and not os.path.exists(os.path.join(work, "fetched", "native.previous")), (held, forced))

    # The dump itself: it writes under the temporary folder and downloads from files.
    away = {"argv": ["--arch", "arm64", "--dest", os.path.join(work, "fetched", "away"),
                     "--archive-dir", os.path.join(work, "downloads", "away")],
            "appcast": feed(valid).replace(address, NATIVE_FEED_HOST + NATIVE_ARCHIVE)}
    outside = dict(away, appcast=feed(valid), argv=["--arch", "arm64", "--dest", "/Applications/nowhere"])
    refused = [run("--debug-dump", "vendor-feed", sent=json.dumps(asked).encode("utf-8"))
               for asked in (away, outside)]
    check("the Swift engine's dump refuses to download from another host or to write outside scratch",
          [said.returncode for said in refused] == [1, 1] and not refused[0].stdout + refused[1].stdout
          and b"only from a file" in refused[0].stderr
          and b"only under the temporary folder" in refused[1].stderr
          and not os.path.exists(os.path.join(work, "downloads", "away")),
          [(said.returncode, said.stderr[-200:]) for said in refused])


def _range_server(content):
    """A server on this machine alone, for downloads: /whole ignores a range, /range
    honours one, /unsized gives no length, /gone is not there. Returns (server, address)."""
    import http.server

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, *_):
            pass

        def do_GET(self):
            asked = self.headers.get("Range") or ""
            self.server.asked.append((self.path, asked, self.headers.get("User-Agent")))
            if self.path == "/gone":
                self.send_error(404)
                return
            body, status = content, 200
            if self.path == "/range" and asked.startswith("bytes="):
                body, status = content[int(asked[6:].rstrip("-")):], 206
            self.send_response(status)
            if self.path != "/unsized":
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.asked = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, "http://127.0.0.1:%d" % server.server_address[1]


def check_native_vendor_download(dumped, vendor_fetch, work, archive):
    """Downloads: from a file, and from a server on this machine that honours a range
    or does not. Neither engine is pointed at any other host."""
    content = _read(archive)
    size = len(content)

    def fetched(address, name, expected=0, resume=False, part=None):
        ends = []
        for engine in ("python", "native"):
            destination = os.path.join(work, "got", engine, name)
            os.makedirs(os.path.dirname(destination), exist_ok=True)
            if part is not None:
                with open(destination + ".part", "wb") as fh:
                    fh.write(part)
            if engine == "python":
                end = _vendor_step(vendor_fetch, lambda _: {"size": vendor_fetch.download(
                    address, destination, expected_length=expected, resume=resume)})
            else:
                _, end = dumped("vendor-download", {"url": address, "destination": destination,
                                                    "expected": expected, "resume": resume})
            end = json.loads(json.dumps(end or {}).replace(os.path.dirname(destination), "<folder>"))
            ends.append((end, _read(destination), _read(destination + ".part")))
        return ends

    def same(ends, landed=True):
        return ends[0] == ends[1] and (ends[0][1] == content) is landed

    local = "file://" + archive
    whole, short = fetched(local, "whole.zip", size), fetched(local, "short.zip", size + 1)
    again = fetched(local, "again.zip", size, resume=True, part=b"left over")
    check("a download from a file lands whole for both, by way of a .part, and says the same",
          same(whole) and whole[0][2] is None
          and whole[0][0] == {"size": size, "log": ["downloading whole.zip (0 MB)",
                                                    "downloaded 0 MB to <folder>/whole.zip"]}, whole)
    check("one that is not the size the feed declared is refused by both, and stays a .part",
          same(short, landed=False) and short[0][2] == content
          and "size mismatch: got %d bytes, the feed declared %d." % (size, size + 1)
          in short[0][0]["died"] and "The download looks truncated; try again." in short[0][0]["died"]
          and "--resume" not in short[0][0]["died"], short)
    check("a resume the other end does not honour starts over for both",
          same(again) and again[0][0]["log"][:2] == [
              "resuming at 0 MB", "server ignored the range request; restarting the download"], again)
    gone = fetched("file://" + archive + ".nothing", "gone.zip")
    lead, tail = "fetch-vendor: download failed: ", "\n  url: file://%s.nothing" % archive
    check("a download that cannot start says so, with the address (the reason is the system's own)",
          all(end[0]["died"].startswith(lead) and end[0]["died"].endswith(tail) and end[1] is None
              for end in gone), gone)

    try:
        server, address = _range_server(content)
    except OSError as exc:
        print("      (no server can listen on this machine: %s; downloads over HTTP are not compared)" % exc)
        return
    try:
        half = content[:size // 2]
        plain = fetched(address + "/whole", "http.zip", size)
        if not same(plain[:1] * 2):
            print("      (this engine cannot reach a server on this machine: %s; downloads over HTTP "
                  "are not compared)" % (plain[0][0],))
            return
        resumed = fetched(address + "/range", "resumed.zip", size, resume=True, part=half)
        ignored = fetched(address + "/whole", "ignored.zip", size, resume=True, part=half)
        unsized = fetched(address + "/unsized", "unsized.zip", size)
        missing = fetched(address + "/gone", "missing.zip", size)
        beyond = fetched(address + "/range", "beyond.zip", size, resume=True, part=content + b"more")
        check("over HTTP both land the same file and say the same, with the length given or not",
              same(plain) and same(unsized) and plain[0][0]["log"] == [
                  "downloading http.zip (0 MB)", "downloaded 0 MB to <folder>/http.zip"], (plain, unsized))
        check("a resume the server honours continues the .part for both, and one it ignores starts over",
              same(resumed) and same(ignored) and resumed[0][0]["log"][0] == "resuming at 0 MB"
              and "server ignored the range request; restarting the download" not in resumed[0][0]["log"]
              and "server ignored the range request; restarting the download" in ignored[0][0]["log"],
              (resumed[0][0], resumed[1][0], ignored[0][0], ignored[1][0]))
        check("a refusal by the server, and a .part longer than the file, end the same way for both",
              same(missing, landed=False) and same(beyond, landed=False)
              and missing[0][0]["died"] == "fetch-vendor: download failed: HTTP 404 for %s/gone" % address
              and "size mismatch" in beyond[0][0]["died"], (missing, beyond))
        agents = set(agent for _, _, agent in server.asked)
        ranges = sorted(set(asked for path, asked, _ in server.asked if path == "/range"))
        check("both ask as the same client, and for the same range",
              agents == {vendor_fetch.USER_AGENT} and ranges == ["bytes=%d-" % (size // 2),
                                                               "bytes=%d-" % (size + 4)], (agents, ranges))
    finally:
        server.shutdown()
        server.server_close()


def check_native_vendor_trees(native, run, dumped, config, vendor_fetch, work):
    """Code signatures, and a tree put in place: --install-vendor and --restore-vendor
    run by both engines on folders of their own, from a made-up Codex app. Its pieces are
    not OpenAI's, so every copy fails its check: what is compared is what each engine says
    and what it leaves where."""
    import shlex
    trees = os.path.join(work, "trees")
    _fake_tree(os.path.join(trees, "unsigned"), "unsigned")
    _fake_tree(os.path.join(trees, "partial"), "partial", node=False)
    os.chmod(os.path.join(trees, "partial", "bin", "node_repl"), 0o644)
    os.makedirs(os.path.join(trees, "empty"))
    _fake_tree(os.path.join(trees, "signed"), "signed")
    signed = os.path.join(trees, "signed", "bin")
    adhoc = [subprocess.run(["/usr/bin/codesign", "-s", "-", "-i", identifier, os.path.join(signed, name)],
                            stdin=subprocess.DEVNULL, capture_output=True, timeout=60).returncode
             for name, identifier in (("node", "node"), ("node_repl", "somebody.else"))]
    asked = [{"tree": os.path.join(trees, name)}
             for name in ("unsigned", "partial", "empty", "signed", "nowhere")]
    asked.append({"app": os.path.join(work, "built", "ChatGPT.app")})
    differing = []
    for target in asked:
        logged = []
        if "app" in target:
            ok, report = vendor_fetch.verify_tree_from_app(target["app"], logged.append)
        else:
            ok, report = vendor_fetch.verify_tree(target["tree"], logged.append)
        _, said = dumped("vendor-verify", target)
        if said != {"ok": ok, "report": report, "log": logged} or ok:
            differing.append((target, ok, report, said))
    check("code signatures are judged the same, piece by piece: unsigned, missing, not executable "
          "(%d trees)" % len(asked), not differing, differing[:1])
    if adhoc == [0, 0]:
        _, report = vendor_fetch.verify_tree(os.path.join(trees, "signed"), lambda _: None)
        check("a piece with a valid signature that is not OpenAI's team's is refused by both, for its team",
              "bin/node: TeamIdentifier is 'not set', expected '2DC432GLL2'" in report["errors"]
              and "bin/node_repl: TeamIdentifier is 'not set', expected '2DC432GLL2'" in report["errors"]
              and not report["components"], report)
    else:
        print("      (codesign cannot sign here; a piece signed by somebody else is not compared)")

    # The two commands. Each engine gets folders of its own; the source is the same.
    # Each engine names itself in a hint, the Swift one by where its binary really is.
    entries = {"python": shlex.quote(config.ENTRY),
               "native": (dumped("vendor-constants")[1] or {}).get("entry") or shlex.quote(native)}
    programs = {"python": [sys.executable, LAUNCHER], "native": None}

    def both(*argv, name="tree", app=None):
        ends = []
        for engine in ("python", "native"):
            dest = os.path.join(work, "placed", engine, name)
            given = [arg.replace("<dest>", dest) for arg in argv]
            said = run(*given, program=programs[engine] and programs[engine] + given,
                       env=dict(os.environ, CODEX_APP_PATH=app or os.environ["CODEX_APP_PATH"]))
            words = [text.decode("utf-8", "replace").replace(dest, "<dest>")
                     .replace(entries[engine], "<entry>") for text in (said.stdout, said.stderr)]
            ends.append((said.returncode, words[0], words[1], _listing(dest), _listing(dest + ".previous")))
        return ends

    def marked(text, name="tree"):
        for engine in ("python", "native"):
            _put(os.path.join(work, "placed", engine, name, "mark"), text)

    def seed(mark, name="tree", suffix="", node=True):
        for engine in ("python", "native"):
            _fake_tree(os.path.join(work, "placed", engine, name) + suffix, mark, node=node)

    steps = [("nothing is kept yet", both("--restore-vendor", "<dest>"))]
    steps.append(("a first copy", both("--install-vendor", "<dest>")))
    # Because the failed first copy left nothing behind, seed a complete runtime and a
    # complete previous one to check --force, refusal without --force, and --restore-vendor.
    seed("in use")
    seed("kept good", suffix=".previous")
    steps.append(("a second, not forced", both("--install-vendor", "<dest>")))
    steps.append(("a second, forced", both("--install-vendor", "<dest>", "--force")))
    steps.append(("restore with unsigned previous", both("--restore-vendor", "<dest>")))
    steps.append(("restore with = syntax", both("--restore-vendor=<dest>")))
    # Forced copy when no .previous exists must not create one on verification failure.
    seed("solo", name="solo")
    steps.append(("forced without previous", both("--install-vendor", "<dest>", "--force", name="solo")))
    # Incomplete .previous is refused as no previous runtime.
    seed("active", name="halfprev")
    seed("broken-prev", name="halfprev", suffix=".previous", node=False)
    steps.append(("restore with incomplete previous", both("--restore-vendor", "<dest>", name="halfprev")))
    steps.append(("a path spelled the long way",
                  both("--install-vendor", "<dest>/./x/../", "--force", name="other")))
    lacking = os.path.join(work, "lacking", "ChatGPT.app")
    _fake_codex(lacking, node=False)
    steps.append(("a source without node", both("--install-vendor", "<dest>", name="none", app=lacking)))
    differing = [(label, ends) for label, ends in steps if ends[0] != ends[1]]
    said = {label: ends[0] for label, ends in steps}
    check("--install-vendor and --restore-vendor say the same, exit the same and leave the same files "
          "(%d steps)" % len(steps), not differing, differing[:1])
    check("with nothing kept there is nothing to restore; a failed first copy leaves nothing behind",
          said["nothing is kept yet"][:2] == (1, "no previous runtime is kept at <dest>.previous\n")
          and said["a first copy"][0] == 1
          and said["a first copy"][1].startswith(
              "staged copy for <dest> failed verification: Codex Computer Use.app: ")
          and said["a first copy"][3:] == ({}, {})
          and said["a first copy"][2].split("\n")[:4] == [
              "[codex-computer-use] installing from the installed Codex app",
              "[codex-computer-use] copied Codex Computer Use.app",
              "[codex-computer-use] copied bin/node_repl",
              "[codex-computer-use] copied bin/node"], said["a first copy"][:3])
    check("a runtime that is there is copied over only with --force",
          said["a second, not forced"][:3] == (
              1, "<dest>/Codex Computer Use.app already exists; pass --force to replace it\n", ""),
          said["a second, not forced"][:3])
    forced = said["a second, forced"]
    solo = said["forced without previous"]
    back, again = said["restore with unsigned previous"], said["restore with = syntax"]
    halfprev = said["restore with incomplete previous"]
    check("a forced copy that fails verification leaves both the runtime in use and .previous untouched",
          forced[0] == 1 and forced[1].startswith("staged copy for <dest> failed verification: ")
          and forced[3] == said["a second, not forced"][3]
          and forced[4] == said["a second, not forced"][4]
          and "[codex-computer-use] kept the replaced runtime as <dest>.previous" not in forced[2]
          and solo[0] == 1 and solo[3] and solo[4] == {},
          (forced[:3], solo[:3], solo[4]))
    check("restore refuses an unverified or incomplete .previous without swapping",
          back[0] == 1 and back[1].startswith("previous runtime at <dest>.previous failed verification: ")
          and back[3] == forced[3] and back[4] == forced[4] and again == back
          and halfprev[:2] == (1, "no previous runtime is kept at <dest>.previous\n")
          and "mark" in halfprev[3], (back[:3], halfprev[:3]))
    check("and without a whole source nothing is copied",
          said["a source without node"][:3] == (
              1, "no usable runtime to copy from (missing: node).\n  Install the Codex desktop app, "
                 "or download one: <entry> --fetch-vendor\n", "")
          and said["a source without node"][3:] == ({}, {}), said["a source without node"])
    left = sorted(os.listdir(os.path.join(work, "placed", "native")))
    check("only complete or seeded trees stay: nothing staged, parked, or half copied",
          left == sorted(os.listdir(os.path.join(work, "placed", "python")))
          == ["halfprev", "halfprev.previous", "solo", "tree", "tree.previous"], left)

    # Direct tree operations (mid-copy failures, incomplete trees, atomic swaps) compared across both engines.
    src_good = os.path.join(trees, "op-source")
    _fake_tree(src_good, "src-good")
    src_mid = os.path.join(trees, "op-mid")
    _fake_tree(src_mid, "src-mid")
    os.chmod(os.path.join(src_mid, "bin", "node"), 0o000)

    def tree_op(engine, op, dest, service="", bin_dir=""):
        if engine == "python":
            def step(log):
                if op == "complete":
                    return {"complete": vendor_fetch.tree_complete(dest)}
                if op == "install":
                    return {"dest": vendor_fetch.install_tree(service, bin_dir, dest, log)}
                if op == "set-aside":
                    return {"previous": vendor_fetch.set_aside(dest, log)}
                if op == "restore":
                    return {"restored": vendor_fetch.restore_previous(dest, log)}
                raise AssertionError(op)
            if op == "complete":
                return {"complete": vendor_fetch.tree_complete(dest)}
            try:
                return _vendor_step(vendor_fetch, step)
            except Exception as exc:
                return {"died": str(exc), "log": []}
        _, out = dumped("vendor-tree-op", {"op": op, "destination": dest, "service": service, "bin": bin_dir})
        return out

    def both_op(case, op, setup, service="", bin_dir=""):
        ends = []
        for engine in ("python", "native"):
            folder = os.path.join(work, "tree-ops", engine, case)
            os.makedirs(folder, exist_ok=True)
            dest = os.path.join(folder, "macos")
            setup(dest)
            # Capture logs on Python even when RuntimeError/OSError is raised.
            if engine == "python" and op != "complete":
                logged = []
                try:
                    if op == "install":
                        res = {"dest": vendor_fetch.install_tree(service, bin_dir, dest, logged.append)}
                    elif op == "set-aside":
                        res = {"previous": vendor_fetch.set_aside(dest, logged.append)}
                    else:
                        res = {"restored": vendor_fetch.restore_previous(dest, logged.append)}
                except Exception as exc:
                    res = {"died": str(exc)}
                res["log"] = logged
            else:
                res = tree_op(engine, op, dest, service, bin_dir)
            text = json.dumps(res).replace(dest, "<dest>")
            ends.append((json.loads(text), sorted(os.listdir(folder)),
                         _listing(dest), _listing(dest + ".previous")))
        return ends

    try:
        op_cases = [
            ("install-first", "install", lambda d: None,
             os.path.join(src_good, "Codex Computer Use.app"), os.path.join(src_good, "bin")),
            ("install-replace", "install", lambda d: (_fake_tree(d, "v1"), _fake_tree(d + ".previous", "v0")),
             os.path.join(src_good, "Codex Computer Use.app"), os.path.join(src_good, "bin")),
            ("install-over-incomplete", "install",
             lambda d: (_fake_tree(d, "half", node=False), _fake_tree(d + ".previous", "v0")),
             os.path.join(src_good, "Codex Computer Use.app"), os.path.join(src_good, "bin")),
            ("ditto-fail-first", "install", lambda d: None,
             os.path.join(trees, "no-such.app"), os.path.join(src_good, "bin")),
            ("ditto-fail-replace", "install", lambda d: (_fake_tree(d, "v1"), _fake_tree(d + ".previous", "v0")),
             os.path.join(trees, "no-such.app"), os.path.join(src_good, "bin")),
            ("midcopy-fail-first", "install", lambda d: None,
             os.path.join(src_mid, "Codex Computer Use.app"), os.path.join(src_mid, "bin")),
            ("midcopy-fail-replace", "install", lambda d: (_fake_tree(d, "v1"), _fake_tree(d + ".previous", "v0")),
             os.path.join(src_mid, "Codex Computer Use.app"), os.path.join(src_mid, "bin")),
            ("set-aside-incomplete", "set-aside",
             lambda d: (_fake_tree(d, "half", node=False), _fake_tree(d + ".previous", "v0")), "", ""),
            ("restore-incomplete-prev", "restore",
             lambda d: (_fake_tree(d, "v1"), _fake_tree(d + ".previous", "half", node=False)), "", ""),
            ("restore-over-incomplete", "restore",
             lambda d: (_fake_tree(d, "half", node=False), _fake_tree(d + ".previous", "v0")), "", ""),
            # Follow-up A: interrupted swap (.swap / .previous.old) recovery interleavings.
            ("recover-swap-install", "install",
             lambda d: _fake_tree(d + ".swap", "v1"),
             os.path.join(src_good, "Codex Computer Use.app"), os.path.join(src_good, "bin")),
            ("recover-swap-install-fail", "install",
             lambda d: _fake_tree(d + ".swap", "v1"),
             os.path.join(trees, "no-such.app"), os.path.join(src_good, "bin")),
            ("recover-swap-restore-with-prev", "restore",
             lambda d: (_fake_tree(d + ".swap", "v1"), _fake_tree(d + ".previous", "v0")), "", ""),
            ("recover-swap-restore-no-prev", "restore",
             lambda d: _fake_tree(d + ".swap", "v1"), "", ""),
            ("recover-swap-set-aside", "set-aside",
             lambda d: _fake_tree(d + ".swap", "v1"), "", ""),
            ("discard-incomplete-swap-install", "install",
             lambda d: _fake_tree(d + ".swap", "half", node=False),
             os.path.join(src_good, "Codex Computer Use.app"), os.path.join(src_good, "bin")),
            ("discard-incomplete-swap-restore", "restore",
             lambda d: _fake_tree(d + ".swap", "half", node=False), "", ""),
            ("discard-swap-when-dest-present", "install",
             lambda d: (_fake_tree(d, "v2"), _fake_tree(d + ".swap", "v1")),
             os.path.join(src_good, "Codex Computer Use.app"), os.path.join(src_good, "bin")),
            ("recover-prev-old-restore", "restore",
             lambda d: (_fake_tree(d, "v2"), _fake_tree(d + ".previous.old", "v0")), "", ""),
            ("recover-prev-old-install-over-half", "install",
             lambda d: (_fake_tree(d, "half", node=False), _fake_tree(d + ".previous.old", "v0")),
             os.path.join(src_good, "Codex Computer Use.app"), os.path.join(src_good, "bin")),
            ("discard-prev-old-when-prev-present", "restore",
             lambda d: (_fake_tree(d, "v2"), _fake_tree(d + ".previous", "v1"),
                        _fake_tree(d + ".previous.old", "v0")), "", ""),
            ("discard-incomplete-prev-old-restore", "restore",
             lambda d: (_fake_tree(d, "v2"), _fake_tree(d + ".previous.old", "half", node=False)), "", ""),
            ("recover-both-swap-and-prev-old", "restore",
             lambda d: (_fake_tree(d + ".swap", "v1"), _fake_tree(d + ".previous.old", "v0")), "", ""),
        ]
        op_results = {name: both_op(name, op, setup, svc, bd) for name, op, setup, svc, bd in op_cases}
    finally:
        os.chmod(os.path.join(src_mid, "bin", "node"), 0o755)
    op_diff = [(name, pair) for name, pair in op_results.items() if pair[0] != pair[1]]
    check("staged install, mid-copy failure and incomplete-tree handling match across both engines (%d cases)"
          % len(op_cases), not op_diff, op_diff[:1])
    mid_first = op_results["midcopy-fail-first"][0]
    mid_rep = op_results["midcopy-fail-replace"][0]
    over_inc = op_results["install-over-incomplete"][0]
    rest_over = op_results["restore-over-incomplete"][0]
    check("mid-copy failures leave no half tree and never disturb the runtime in use or .previous",
          "died" in mid_first[0] and mid_first[1] == []
          and "died" in mid_rep[0] and mid_rep[1] == ["macos", "macos.previous"]
          and _read(os.path.join(work, "tree-ops", "python", "midcopy-fail-replace", "macos", "mark")) == b"v1"
          and _read(os.path.join(work, "tree-ops", "python", "midcopy-fail-replace", "macos.previous", "mark")) == b"v0"
          and over_inc[1] == ["macos", "macos.previous"]
          and _read(os.path.join(work, "tree-ops", "python", "install-over-incomplete", "macos.previous", "mark")) == b"v0"
          and rest_over[0].get("restored") is True and rest_over[1] == ["macos"],
          (mid_first[:2], mid_rep[:2], over_inc[:2], rest_over[:2]))
    def mark_of(engine, case, suffix=""):
        return _read(os.path.join(work, "tree-ops", engine, case, "macos" + suffix, "mark"))
    check("interrupted .swap and .previous.old are recovered when their home is empty and complete, else removed",
          op_results["recover-swap-install"][0][1] == ["macos", "macos.previous"]
          and mark_of("python", "recover-swap-install", ".previous") == b"v1"
          and op_results["recover-swap-install-fail"][0][1] == ["macos"]
          and mark_of("python", "recover-swap-install-fail") == b"v1"
          and op_results["recover-swap-restore-with-prev"][0][0].get("restored") is True
          and mark_of("python", "recover-swap-restore-with-prev") == b"v0"
          and mark_of("python", "recover-swap-restore-with-prev", ".previous") == b"v1"
          and op_results["recover-swap-restore-no-prev"][0][0].get("restored") is False
          and op_results["recover-swap-restore-no-prev"][0][1] == ["macos"]
          and mark_of("python", "recover-swap-restore-no-prev") == b"v1"
          and op_results["recover-swap-set-aside"][0][1] == ["macos.previous"]
          and mark_of("python", "recover-swap-set-aside", ".previous") == b"v1"
          and op_results["discard-incomplete-swap-install"][0][1] == ["macos"]
          and op_results["discard-incomplete-swap-restore"][0][1] == []
          and op_results["discard-swap-when-dest-present"][0][1] == ["macos", "macos.previous"]
          and mark_of("python", "discard-swap-when-dest-present", ".previous") == b"v2"
          and op_results["recover-prev-old-restore"][0][0].get("restored") is True
          and mark_of("python", "recover-prev-old-restore") == b"v0"
          and mark_of("python", "recover-prev-old-restore", ".previous") == b"v2"
          and op_results["recover-prev-old-install-over-half"][0][1] == ["macos", "macos.previous"]
          and mark_of("python", "recover-prev-old-install-over-half", ".previous") == b"v0"
          and mark_of("python", "discard-prev-old-when-prev-present") == b"v1"
          and op_results["discard-prev-old-when-prev-present"][0][1] == ["macos", "macos.previous"]
          and op_results["discard-incomplete-prev-old-restore"][0][0].get("restored") is False
          and op_results["discard-incomplete-prev-old-restore"][0][1] == ["macos"]
          and op_results["recover-both-swap-and-prev-old"][0][0].get("restored") is True
          and mark_of("python", "recover-both-swap-and-prev-old") == b"v0"
          and mark_of("python", "recover-both-swap-and-prev-old", ".previous") == b"v1",
          {k: v[0][1] for k, v in op_results.items() if k.startswith(("recover-", "discard-"))})

    # PATH poisoning check: neither engine calls codesign, unzip or ditto via PATH.
    poison = os.path.join(work, "poison-bin")
    sentinel = os.path.join(work, "poison-hit.log")
    for tool in ("codesign", "unzip", "ditto"):
        _put(os.path.join(poison, tool), "#!/bin/sh\necho %s >> '%s'\nexit 0\n" % (tool, sentinel), 0o755)
    poison_env = dict(os.environ, PATH=poison + os.pathsep + os.environ.get("PATH", ""))
    kept_path = os.environ.get("PATH")
    os.environ["PATH"] = poison_env["PATH"]
    try:
        vendor_fetch.verify_tree(os.path.join(trees, "unsigned"), lambda *_: None)
        dumped("vendor-verify", {"tree": os.path.join(trees, "unsigned")}, env=poison_env)
        vendor_fetch.install_tree(os.path.join(src_good, "Codex Computer Use.app"),
                                  os.path.join(src_good, "bin"), os.path.join(work, "path-py"), lambda *_: None)
        dumped("vendor-tree-op", {"op": "install", "destination": os.path.join(work, "path-sw"),
                                  "service": os.path.join(src_good, "Codex Computer Use.app"),
                                  "bin": os.path.join(src_good, "bin")}, env=poison_env)
        _vendor_step(vendor_fetch, lambda log: {
            "app": vendor_fetch.extract_from_zip(os.path.join(work, "shipped", "not.zip"),
                                                 os.path.join(work, "path-u-py"), log)})
        os.makedirs(os.path.join(work, "path-u-sw"), exist_ok=True)
        dumped("vendor-extract", {"archive": os.path.join(work, "shipped", "not.zip"),
                                  "workdir": os.path.join(work, "path-u-sw")}, env=poison_env)
    finally:
        if kept_path is None:
            os.environ.pop("PATH", None)
        else:
            os.environ["PATH"] = kept_path
    check("neither engine runs codesign, unzip or ditto through PATH",
          not os.path.exists(sentinel) and vendor_fetch.tree_complete(os.path.join(work, "path-py"))
          and vendor_fetch.tree_complete(os.path.join(work, "path-sw")),
          _read(sentinel))


def check_native_vendor_report(native, run, dumped, source, config, guard, vendor_fetch, work):
    """What --vendor prints and what the management app is told, in a HOME with no
    runtime, with one, and with one kept beside it; and when replacing a tree stops what
    still runs the old one. Nothing is stopped here: both engines only say they would."""
    import re
    import shlex
    from lib import daemon
    home_tree = config.VENDOR_HOME_TREE
    # Each engine names itself in a hint, the Swift one by where its binary really is.
    entries = {"python": shlex.quote(config.ENTRY),
               "native": (dumped("vendor-constants")[1] or {}).get("entry") or shlex.quote(native)}

    def table():
        ours = run("--vendor", program=[sys.executable, LAUNCHER, "--vendor"])
        theirs = run("--vendor")
        return [(said.returncode, said.stdout.decode("utf-8").replace(entries[engine], "<entry>"))
                for engine, said in (("python", ours), ("native", theirs))]

    def report():
        return json.loads(json.dumps(source._manage_vendor())), dumped("vendor-report")[1]

    def origin(destination):
        chosen = guard._install_source(os.path.abspath(os.path.expanduser(destination)))
        ours = {"origin": guard.install_origin(destination), "source": list(chosen),
                "missing": guard._missing_pieces(chosen[1], chosen[2])}
        return ours, dumped("vendor-origin", {"destination": destination})[1]

    def provenance(text):
        _put(os.path.join(work, "provenance", "provenance.json"), text)
        return (source._vendor_provenance(os.path.join(work, "provenance")),
                dumped("vendor-provenance-read", {"tree": os.path.join(work, "provenance")})[1])

    states = ["no runtime", "part of one", "one in use and one kept"]
    tables, reports = [table()], [report()]
    origins = [origin(home_tree), origin("~/elsewhere")]
    _fake_tree(home_tree, "in use", node=False)
    tables.append(table())
    reports.append(report())
    origins.append(origin(os.path.join(work, "x", "..", "y")))
    _put(os.path.join(home_tree, "bin", "node"), "#!/bin/sh\n", 0o755)
    _put(os.path.join(home_tree, "provenance.json"), json.dumps({
        "feed": {"version": vendor_fetch.VERIFIED_VERSIONS[0]["version"],
                 "release_date": "Fri, 20 Nov 2026"},
        "origin": {"kind": "archive"}, "signature": {"checked": True},
        "fetched_at": "2026-11-27T10:00:00Z"}))
    _fake_tree(home_tree + ".previous", "kept", node=False)
    half_prev_report = report()
    _put(os.path.join(home_tree + ".previous", "bin", "node"), "#!/bin/sh\n", 0o755)
    tables.append(table())
    reports.append(report())
    origins += [origin(home_tree), origin(os.path.join(work, "elsewhere")),
                origin("~/.codex-computer-use/vendor/macos/")]

    check("--vendor prints the same with %s" % ", with ".join(states),
          all(pair[0] == pair[1] and pair[0][0] == 0 for pair in tables)
          and tables[0][0][1].startswith("resolved: (none)\n")
          and "<entry> --fetch-vendor" in tables[0][0][1]
          and tables[1][0][1].startswith("resolved: (none)\n")
          and "<entry> --fetch-vendor" in tables[1][0][1]
          and tables[2][0][1].startswith("resolved: %s\n" % home_tree) and "<-" in tables[2][0][1],
          [pair for pair in tables if pair[0] != pair[1]][:1] or tables[1])
    check("--manage vendor tells the management app the same in each: in use, kept, copy source",
          all(ours == theirs and ours for ours, theirs in reports)
          and half_prev_report[0] == half_prev_report[1] and half_prev_report[0]["previous"] is None
          and reports[0][0]["inUse"] is None and reports[0][0]["copySource"] == "the installed Codex app"
          and reports[1][0]["inUse"] is None
          and reports[2][0]["previous"]["path"] == home_tree + ".previous"
          and reports[2][0]["provenance"]["verified"] is True
          and reports[2][0]["service"]["version"] == "1.2.3",
          [pair for pair in reports if pair[0] != pair[1]][:1] or half_prev_report or reports[2][0])
    check("a copy would come from the same place for both: the Codex app, or the tree in use (%d cases)"
          % len(origins), all(ours == theirs for ours, theirs in origins)
          and origins[0][0]["origin"] == "the installed Codex app"
          and origins[2][0]["origin"] == "the installed Codex app"
          and origins[-2][0]["origin"] == home_tree
          and origins[-1][0]["origin"] == "the installed Codex app",
          [pair for pair in origins if pair[0] != pair[1]][:1])

    records = ['{"feed": {"version": "%s", "release_date": "d", "verified_pin": false}, "origin": '
               '{"kind": "archive"}, "signature": {"checked": true}, "fetched_at": "t"}'
               % vendor_fetch.VERIFIED_VERSIONS[0]["version"],
               '{"feed": {"version": "0.0.1", "verified_pin": true}}', "{}", "[]", '"text"', "{not json",
               '{"feed": "text"}', '{"feed": null, "origin": []}', '{"origin": [1]}', '{"signature": 5}',
               '{"signature": {"checked": "yes"}}', '{"signature": {"checked": 0}}',
               '{"feed": {"version": 5}, "fetched_at": 7, "origin": {"kind": ["a"]}}', ""]
    held = [provenance(text) for text in records]
    absent = (source._vendor_provenance(os.path.join(work, "no such tree")),
              dumped("vendor-provenance-read", {"tree": os.path.join(work, "no such tree")})[1])
    check("a tree's provenance.json is read the same, and the same ones are no record (%d, %d none)"
          % (len(held), [ours for ours, _ in held].count(None)),
          all(ours == theirs for ours, theirs in held + [absent]) and held[0][0]["verified"] is True
          and held[1][0]["verified"] is False and absent[0] is None,
          [(text, pair) for text, pair in zip(records, held) if pair[0] != pair[1]][:1])

    asked = {"origin": {"kind": "archive", "path": "/tmp/café/a.zip", "url": NATIVE_FEED_HOST + "a.zip"},
             "app": {"bundle_id": "com.openai.codex", "version": "26.1120.50957", "build": "30866"},
             "release": {"version": "26.1120.50957", "date": "Fri, 20 Nov 2026 18:22:11 +0000",
                         "verified": True},
             "signature": {"checked": True, "ok": True, "pubkey": vendor_fetch.SPARKLE_PUBKEY_B64,
                           "ed_signature": "c2lnbmVk"},
             "components": {"bin/node": {"identifier": "node", "team": "2DC432GLL2"},
                            "Codex Computer Use.app": {"identifier": None, "team": "2DC432GLL2"}}}
    os.makedirs(os.path.join(work, "recorded"))
    logged = []
    path = vendor_fetch.write_provenance(os.path.join(work, "recorded"), vendor_fetch.provenance_record(
        asked["origin"], asked["app"], asked["release"], asked["signature"],
        {"components": asked["components"]}), logged.append)
    theirs = run("--debug-dump", "vendor-provenance", sent=json.dumps(asked).encode("utf-8")).stdout

    def undated(text):
        return re.sub(rb'"fetched_at": "[0-9TZ:-]{20}"', b'"fetched_at": "<now>"', text)

    check("provenance.json is written the same, byte for byte but for the time",
          undated(theirs) == undated(_read(path) or b"") and b"<now>" in undated(theirs)
          and b'"tool": "codex-computer-use"' in theirs and b"tools/fetch-vendor.py" not in theirs
          and logged == ["wrote %s" % path], theirs.decode("utf-8", "replace"))

    # Replacing the tree in use stops what runs the old one. Here both only say so.
    os.symlink(home_tree, os.path.join(work, "tree-link"))
    replaced = [home_tree, home_tree + "/", os.path.join(work, "tree-link"),
                "~/.codex-computer-use/vendor/macos", os.path.join(home_tree, "bin", ".."),
                home_tree + ".previous", os.path.join(work, "elsewhere"),
                os.path.join(work, "no such tree"), ""]
    stopped, keep = [], (daemon.stop, guard.retire_running)
    daemon.stop = lambda: stopped.append("daemon")
    guard.retire_running = lambda log=None: stopped.append("service")
    differing = []
    try:
        for named in replaced:
            del stopped[:]
            source._runtime_replaced(named)
            _, said = dumped("vendor-replaced", {"tree": named})
            whole = stopped == ["daemon", "service"]
            if said != {"retired": whole} or not (whole or stopped == []):
                differing.append((named, list(stopped), said))
    finally:
        daemon.stop, guard.retire_running = keep
    check("what runs the old runtime would be stopped by both for the tree in use, however it is "
          "named, and for no other (%d trees)" % len(replaced), not differing, differing[:2])

    flags = [run("--fetch-vendor", "--dry-run", "--force", "--call"), run("--force=1"),
             run("--install-vendor", "--nope"), run("--vendor-list", "--nope")]
    check("the runtime's flags are the Swift engine's own now: none is refused as missing",
          all(said.returncode == 2 and b"not in this engine yet" not in said.stderr for said in flags)
          and b"--force takes no value" in flags[1].stderr
          and b"unrecognized argument: --nope" in flags[2].stderr,
          [(said.returncode, said.stderr[-120:]) for said in flags])

    # Refusals through the CLI runtime commands (no network, no swap, nothing retired).
    absent_tree = os.path.join(work, "absent-tree")
    refusals = [
        (["--install-vendor", home_tree], b"already exists; pass --force"),
        (["--restore-vendor", absent_tree], b"no previous runtime is kept"),
    ]
    mismatched = []
    for argv, expected in refusals:
        ours = run(*argv, program=[sys.executable, LAUNCHER] + argv)
        theirs = run(*argv)
        if (ours.returncode, ours.stdout, ours.stderr) != (theirs.returncode, theirs.stdout, theirs.stderr) \
                or theirs.returncode != 1 or expected not in theirs.stdout:
            mismatched.append((argv, (ours.returncode, ours.stdout, ours.stderr),
                               (theirs.returncode, theirs.stdout, theirs.stderr)))
    check("--install-vendor and --restore-vendor refuse the same from both engines",
          not mismatched, mismatched[:1])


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


def check_tools_list(session, expected=None):
    print("== tools/list")
    listing = session.request(2, "tools/list", {}, 20)
    tools = [t.get("name") for t in ((listing or {}).get("result") or {}).get("tools") or []]
    check("exposes exactly the Computer Use tool surface",
          set(tools) == set(expected or EXPECTED_TOOLS), _tool_drift(tools))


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


def check_console_refused():
    """No policy may let Computer Use drive the app its own policy is edited in."""
    print("== the console app is out of reach (offline)")
    try:
        source = _source()
        from lib import config, policy
    except Exception as exc:
        check("server.py imports", False, exc)
        return
    console = {"bundle_id": config.CONSOLE_BUNDLE_ID, "display_name": "CUA Console",
               "app_path": "/Applications/CUA Console.app"}
    wide_open = dict(config.policy_from({"mode": "open", "allow": [config.CONSOLE_BUNDLE_ID]}),
                     _session_approvals={config.CONSOLE_BUNDLE_ID: "accepted"})
    try:
        policy.authorize(wide_open, console, "CUA Console")
        refused = None
    except policy.Denied as exc:
        refused = str(exc)
    check("open mode, the allow list and an approval together do not open it",
          refused is not None and "never drives it" in refused, refused)
    check("the tools are the same 21", len(source.TOOLS) == len(EXPECTED_TOOLS), len(source.TOOLS))


# Stands in for CUA Console's executable: answers the way the request's "name" says,
# and says "always" only while the approval lock is held.
FAKE_PROMPT = """#!/usr/bin/env python3
import json, os, sys, time
asked = json.load(sys.stdin)
how = asked.get("name")
if how == "crash":
    sys.exit(3)
if how == "hang":
    time.sleep(30)
if how == "garbage":
    print("yes of course")
elif how == "locked":
    print(json.dumps({"answer": "always" if os.path.isfile(sys.argv[2]) else "deny"}))
else:
    print(json.dumps({"answer": how, "saw": sorted(asked)}))
"""


def check_approval_dialog():
    """The dialog may be drawn by the console app, but only an answer it gives cleanly
    counts, the approval lock is held meanwhile, and anything else falls back."""
    print("== the approval dialog (offline; no dialog is shown)")
    try:
        from lib import config, dialog
    except Exception as exc:
        check("lib.dialog imports", False, exc)
        return
    work = tempfile.mkdtemp(prefix="cua-prompt-")
    kept = (dialog.LOCK_PATH, dialog._console_bundles, dialog._system_dialog, dialog.PROMPT_GRACE_S)
    try:
        bundle = os.path.join(work, "CUA Console.app")
        binary = os.path.join(bundle, "Contents", "MacOS", "CUAConsole")
        os.makedirs(os.path.dirname(binary))
        lock = os.path.join(work, "approval.lock")
        with open(binary, "w", encoding="utf-8") as fh:
            # The helper is started as `<binary> --approve`; the lock path is baked in.
            fh.write(FAKE_PROMPT.replace("sys.argv[2]", repr(lock)))
        os.chmod(binary, 0o755)

        def info(**changes):
            import plistlib
            plist = dict({"CFBundleIdentifier": config.CONSOLE_BUNDLE_ID,
                          "CFBundleExecutable": "CUAConsole", "CUAApprovalPrompt": 1}, **changes)
            with open(os.path.join(bundle, "Contents", "Info.plist"), "wb") as fh:
                plistlib.dump(plist, fh)

        dialog._console_bundles = lambda: [bundle]
        info()
        check("a console that can ask is found", dialog.console_helper() == binary,
              dialog.console_helper())
        info(CFBundleIdentifier="com.example.other")
        check("an app with another bundle id is not asked", dialog.console_helper() is None)
        info(CUAApprovalPrompt=0)
        check("a console too old to ask is not asked", dialog.console_helper() is None)
        info()

        def said(name, **options):
            return dialog.console_answer(binary, {"kind": "app", "name": name, "id": "x.y"},
                                         **options)

        check("its four answers are taken as given",
              [said(name) for name in ("deny", "temporary", "always", "timeout")]
              == [dialog.DENY, dialog.TEMPORARY, dialog.ALWAYS, dialog.TIMEOUT])
        check("any other word, a crash or a missing program is not an answer",
              [said("garbage"), said("crash"), said("unavailable"),
               dialog.console_answer(os.path.join(work, "nowhere"), {"kind": "app"}),
               dialog.console_answer(None, {"kind": "app"})] == [None] * 5)
        dialog.PROMPT_GRACE_S = 0.5
        started = time.time()
        check("one that outstays its timeout counts as nobody answering",
              said("hang", timeout=1) == dialog.TIMEOUT and time.time() - started < 10)

        # ask(): the lock is held while the console asks, and the system dialog is the
        # fallback. Neither a real lock nor a real dialog is involved.
        dialog.LOCK_PATH = lock
        fallbacks = []
        dialog._system_dialog = lambda text, timeout, minutes: fallbacks.append(text) or dialog.DENY
        check("the approval lock is held while the console asks",
              dialog.ask({"kind": "app", "name": "locked", "id": "x.y"}) == dialog.ALWAYS
              and not os.path.exists(lock) and not fallbacks, fallbacks)
        answer = dialog.ask({"kind": "app", "name": "crash", "id": "x.y", "warning": None})
        check("a console that fails hands the question to the system dialog",
              answer == dialog.DENY and len(fallbacks) == 1 and "x.y" in fallbacks[0], fallbacks)
        dialog._console_bundles = lambda: []
        dialog.ask({"kind": "read", "host": "example.com"})
        check("so does having no console at all", len(fallbacks) == 2
              and "example.com" in fallbacks[1], fallbacks)

        # Follow-up D: with a fake console script that answers "always" to every prompt,
        # hosts containing '*' are refused without ever invoking the console or modifying policy.json.
        from lib import policy as policy_mod
        calls_log = os.path.join(work, "prompt-calls.log")
        always_bin = os.path.join(bundle, "Contents", "MacOS", "CUAConsole")
        with open(always_bin, "w", encoding="utf-8") as fh:
            fh.write("#!/usr/bin/env python3\nimport json, sys\n"
                     "asked = json.load(sys.stdin)\n"
                     "with open(%r, 'a', encoding='utf-8') as out:\n"
                     "    out.write(json.dumps(asked) + '\\n')\n"
                     "print(json.dumps({'answer': 'always'}))\n" % calls_log)
        os.chmod(always_bin, 0o755)
        dialog._console_bundles = lambda: [bundle]
        pol_file = os.path.join(work, "wildcard-policy.json")
        with open(pol_file, "w", encoding="utf-8") as fh:
            json.dump({"mode": "ask"}, fh)
        kept_env = {k: os.environ.get(k) for k in ("CUA_MCP_STATE_DIR", "CUA_MCP_POLICY")}
        os.environ["CUA_MCP_STATE_DIR"], os.environ["CUA_MCP_POLICY"] = work, pol_file
        try:
            held = config.load_policy()
            before_pol = _read(pol_file)
            star_refusals = []
            for bad_url in ("https://*/", "https://*.x.example/", "https://foo*bar.example/"):
                try:
                    policy_mod.authorize_browser(held, "write", bad_url)
                    star_refusals.append(None)
                except policy_mod.Denied as exc:
                    star_refusals.append(str(exc))
            after_star_pol = _read(pol_file)
            star_calls = _read(calls_log)
            # Sanity check: a normal host IS asked via the fake console and written to browser.read.
            safe_host = policy_mod.authorize_browser(held, "read", "https://safe.example/")
            after_safe_pol = json.loads((_read(pol_file) or b"{}").decode("utf-8"))
            check("with a fake console answering 'always', '*' hosts are refused without prompting or widening policy",
                  all(msg == "Browser access is not allowed: a page whose host contains '*' cannot be approved or driven."
                      for msg in star_refusals)
                  and after_star_pol == before_pol and star_calls is None
                  and not os.path.exists(config.approvals_path())
                  and safe_host == "safe.example"
                  and after_safe_pol.get("browser", {}).get("read") == ["safe.example"]
                  and _read(calls_log) is not None,
                  (star_refusals, after_star_pol, star_calls, safe_host, after_safe_pol))
        finally:
            for k, v in kept_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
    finally:
        dialog.LOCK_PATH, dialog._console_bundles, dialog._system_dialog, dialog.PROMPT_GRACE_S = kept
        shutil.rmtree(work, ignore_errors=True)


def check_always_allow():
    """"Always allow" writes the allow list; "allow for a while" is what gets remembered."""
    print("== what an approval leaves behind (offline; no dialog is shown)")
    try:
        from lib import config, dialog, policy
    except Exception as exc:
        check("lib.policy imports", False, exc)
        return
    work = tempfile.mkdtemp(prefix="cua-allow-")
    kept_env = {name: os.environ.get(name) for name in ("CUA_MCP_STATE_DIR", "CUA_MCP_POLICY")}
    kept_ask, answers = dialog.ask, []
    dialog.ask = lambda subject, timeout=None, minutes=None: answers.pop(0)
    file = os.path.join(work, "policy.json")
    os.environ["CUA_MCP_STATE_DIR"], os.environ["CUA_MCP_POLICY"] = work, file

    def stored():
        return json.loads((_read(file) or b"{}").decode("utf-8"))

    def app(bundle):
        return {"bundle_id": bundle, "display_name": bundle.split(".")[-1], "app_path": None}

    try:
        with open(file, "w", encoding="utf-8") as fh:
            json.dump({"mode": "ask", "allow": ["com.example.first"], "note": "mine"}, fh)
        held = config.load_policy()
        answers[:] = [dialog.ALWAYS]
        policy.authorize(held, app("com.example.always"), "com.example.always")
        check("always allowing an app writes it onto the allow list",
              stored().get("allow") == ["com.example.first", "com.example.always"], stored())
        check("the rest of the policy file is left as it was",
              stored().get("note") == "mine" and stored().get("mode") == "ask", stored())
        check("nothing is added to the remembered approvals for it",
              "com.example.always" not in config.load_approvals()
              and not held.get("_session_approvals"), config.load_approvals())
        policy.authorize(held, app("com.example.always"), "com.example.always")
        check("the process that asked goes by the list from then on", not answers)

        answers[:] = [dialog.ALWAYS, dialog.ALWAYS]
        policy.authorize_browser(held, "write", "https://Write.example/x")
        policy.authorize_browser(held, "read", "https://read.example/")
        check("always allowing a site writes it onto the read or the write list",
              stored().get("browser") == {"write": ["write.example"], "read": ["read.example"]},
              stored().get("browser"))

        answers[:] = [dialog.TEMPORARY]
        policy.authorize(held, app("com.example.while"), "com.example.while")
        grant = config.load_approvals().get("com.example.while")
        check("allowing for a while is remembered with an end, and writes no list",
              isinstance(grant, dict) and grant.get("until", 0) > time.time()
              and "com.example.while" not in stored()["allow"], grant)

        quiet = config.load_policy()
        quiet["approvals"]["persist"] = False
        answers[:] = [dialog.ALWAYS]
        policy.authorize(quiet, app("com.example.session"), "com.example.session")
        check("with persist off, always lasts as long as the process and touches no file",
              quiet["_session_approvals"].get("com.example.session") == "accepted"
              and "com.example.session" not in stored()["allow"]
              and "com.example.session" not in config.load_approvals(), stored()["allow"])

        # approvals.json holds temporary approvals only: an "always" an earlier
        # version kept there is no approval, and goes at the next write.
        with open(config.approvals_path(), "r", encoding="utf-8") as fh:
            on_file = json.load(fh)
        on_file["com.example.old"] = "accepted"
        with open(config.approvals_path(), "w", encoding="utf-8") as fh:
            json.dump(on_file, fh)
        answers[:] = [dialog.DENY]
        try:
            policy.authorize(config.load_policy(), app("com.example.old"), "com.example.old")
            refused = False
        except policy.Denied:
            refused = True
        check("an always-allow left in approvals.json by an earlier version is not honoured",
              refused and "com.example.old" not in config.load_approvals()
              and "com.example.while" in config.load_approvals(), config.load_approvals())

        with open(file, "w", encoding="utf-8") as fh:
            fh.write("{ not json")
        answers[:] = [dialog.ALWAYS]
        policy.authorize(held, app("com.example.broken"), "com.example.broken")
        check("a policy file that cannot be changed is left alone; the answer holds for this process",
              _read(file) == b"{ not json"
              and held["_session_approvals"].get("com.example.broken") == "accepted"
              and "com.example.broken" not in config.load_approvals(),
              (held.get("_session_approvals"), config.load_approvals()))
    except Exception as exc:
        check("approvals are recorded without an error", False, exc)
    finally:
        dialog.ask = kept_ask
        for name, value in kept_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        shutil.rmtree(work, ignore_errors=True)


def check_denied_sites():
    """A browser driven as an app is read and acted on only off the browser deny list."""
    print("== the browser deny list reaches a browser driven as an app (offline)")
    try:
        source = _source()
        from lib import policy
        server = source.ComputerUseServer(log=lambda *_: None)
    except Exception as exc:
        check("server.py imports", False, exc)
        return
    browser = {"bundle_id": "com.example.browser", "display_name": "Browser", "app_path": None}
    sent = []
    server.call = lambda method, payload, timeout=None: sent.append(method) or {}

    def state(hosts):
        sky = {"text": 'Window: "Page", App: Browser.\n0 window Page'}
        if hosts is not None:
            sky["observedHostnames"] = hosts
        return server._render_state(browser, {"skyshot": sky})

    def refusal(run):
        try:
            run()
        except policy.Denied as exc:
            return str(exc)
        return None

    try:
        server.policy["browser"]["deny"] = ["blocked.example"]
        check("a page off the deny list is read", bool(state(["www.ok.example"])["content"]))
        refused = refusal(lambda: state(["ok.example", "Frame.Blocked.Example"]))
        check("a window with a denied site in it is not read, a frame included",
              refused is not None and "frame.blocked.example" in refused
              and "ok.example," not in refused, refused)
        acted = refusal(lambda: server._perform("Browser", browser, {"pressKey": {"_0": "Return"}}))
        check("and nothing is done in that app while it shows the site",
              acted is not None and not sent, (acted, sent))
        state(["ok.example"])
        server._perform("Browser", browser, {"pressKey": {"_0": "Return"}})
        check("a later look at another page lifts that", len(sent) == 1, sent)
        check("an app that reports no hosts is read as before",
              bool(state(None)["content"]) and bool(state([])["content"]))
        server.policy["browser"]["deny"] = []
        check("with no deny list nothing is withheld",
              bool(state(["frame.blocked.example"])["content"]))
    except Exception as exc:
        check("the deny list is applied without an error", False, exc)


def check_runtime_kept():
    """Replacing a runtime keeps the one it replaces, and that one can be put back."""
    print("== a replaced runtime is kept (offline)")
    try:
        from lib import config, vendor_fetch
    except Exception as exc:
        check("lib.vendor_fetch imports", False, exc)
        return
    work = tempfile.mkdtemp(prefix="cua-runtime-")
    said = []
    try:
        tree = os.path.join(work, "macos")

        def runtime(mark, node=True):
            _fake_tree(tree, mark, node=node)

        def mark(path):
            return (_read(os.path.join(path, "mark")) or b"").decode("utf-8")

        check("nothing is set aside where there is no runtime",
              vendor_fetch.set_aside(tree, said.append) is None
              and not vendor_fetch.restore_previous(tree, said.append))
        runtime("incomplete", node=False)
        check("an incomplete runtime is not set aside",
              vendor_fetch.set_aside(tree, said.append) is None and not os.path.exists(tree + ".previous"))
        shutil.rmtree(tree)
        runtime("first")
        kept = vendor_fetch.set_aside(tree, said.append)
        check("the runtime about to be replaced moves to <tree>.previous",
              kept == tree + ".previous" and mark(kept) == "first" and not os.path.exists(tree),
              kept)
        runtime("second")
        check("restoring swaps the two", vendor_fetch.restore_previous(tree, said.append)
              and mark(tree) == "first" and mark(kept) == "second")
        check("and doing it again swaps them back", vendor_fetch.restore_previous(tree, said.append)
              and mark(tree) == "second" and mark(kept) == "first"
              and sorted(os.listdir(work)) == ["macos", "macos.previous"], os.listdir(work))

        # A build is downloaded and exercised first and joins the list afterwards, so
        # the mark written at download time says nothing; today's list does.
        import server

        def verified(version):
            with open(os.path.join(tree, "provenance.json"), "w", encoding="utf-8") as fh:
                json.dump({"feed": {"version": version, "verified_pin": False}}, fh)
            return (server._vendor_provenance(tree) or {}).get("verified")

        listed = vendor_fetch.VERIFIED_VERSIONS[0]["version"]
        check("a runtime is verified when today's list has its build, whatever its download record says",
              verified(listed) is True and verified("0.0.1") is False, (verified(listed), verified("0.0.1")))
    finally:
        shutil.rmtree(work, ignore_errors=True)


def check_policy_followed(session, env, args):
    """A server that lives as long as its MCP session must act on the policy file as
    it is now: edits apply to the next call, and a file it cannot use stops everything."""
    print("== policy edits reach the running server")
    app = "com.apple.finder"
    try:
        write_policy(env, args, deny=[app])
        refused = session.call_tool(40, "get_app_state", {"app": app}, max(args.timeout, 120))
        check("a deny written to the policy file applies to the next call",
              ((refused or {}).get("result") or {}).get("isError") is True
              and "deny list" in (_first_text(refused) or ""), _first_text(refused))
        with open(env["CUA_MCP_POLICY"], "w", encoding="utf-8") as fh:
            fh.write("{ not a policy")
        stopped = session.call_tool(41, "list_apps", {}, max(args.timeout, 120))
        check("a policy file that cannot be read stops every tool",
              ((stopped or {}).get("result") or {}).get("isError") is True
              and "policy file is fixed" in (_first_text(stopped) or ""), _first_text(stopped))
    finally:
        write_policy(env, args)
    again = session.call_tool(42, "list_apps", {}, max(args.timeout, 120))
    check("the tools run again once it is fixed",
          not ((again or {}).get("result") or {}).get("isError"), _first_text(again))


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
    check_cli_preflight(one_shot)
    check_cli_start_asked_again(one_shot)
    check_cli_status(one_shot)
    check_cli_list_apps(one_shot, os.path.join(state_dir, "appserver-shim.log"))
    took = cli_pace(one_shot)
    check("back-to-back calls each take under %.0f s" % CLI_CALL_LIMIT_S,
          max(took) < CLI_CALL_LIMIT_S, took)
    check_manage(one_shot, args)
    print("== cli, through the daemon")
    socket_path = os.path.join(state_dir, "daemon.sock")
    if len(socket_path.encode("utf-8")) > SOCKET_PATH_MAX:
        print("      (the state directory is too deep for a unix socket; calls stay one-shot)")
        return
    check_cli_daemon(dict(env, CUA_DAEMON_IDLE="120"), socket_path, args)


# The engine the command-line checks run: this one, or the Swift one while it is held
# to the same checks.
PROGRAM = [LAUNCHER]


def run_cli(env, *argv, timeout=180):
    return subprocess.run(PROGRAM + list(argv), env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout)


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


def manage(env, operation, sent=None):
    """(exit code, what `--manage operation` printed) with `sent` as its stdin."""
    done = subprocess.run([LAUNCHER, "--manage", operation], env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, timeout=60,
                          input=None if sent is None else json.dumps(sent).encode("utf-8"),
                          stdin=subprocess.DEVNULL if sent is None else None)
    try:
        return done.returncode, json.loads(done.stdout.decode("utf-8"))
    except ValueError:
        return done.returncode, {}


def check_manage(env, args):
    """The console app's interface: state as JSON, and no write that was not checked."""
    print("== --manage (the console app's interface)")
    code, paths = manage(env, "paths")
    check("paths names the state files", code == 0 and paths.get("policy") == env["CUA_MCP_POLICY"]
          and os.path.basename(str(paths.get("approvals"))) == "approvals.json", paths)
    code, held = manage(env, "policy-get")
    stored = held.get("stored") or {}
    check("policy-get returns the stored policy and what it stands for",
          code == 0 and stored.get("mode") == "open" and held.get("error") is None
          and (held.get("policy") or {}).get("browser") == {"read": [], "write": [], "deny": []},
          held)
    before = _read(env["CUA_MCP_POLICY"])
    code, answer = manage(env, "policy-set", dict(stored, mode="anything-goes"))
    check("policy-set refuses a policy the server would not start on",
          code == 1 and answer.get("ok") is False and "mode" in str(answer.get("error")), answer)
    code, answer = manage(env, "policy-set", dict(stored, allow="com.apple.TextEdit"))
    check("policy-set refuses a list of the wrong kind", code == 1 and answer.get("ok") is False,
          answer)
    check("a refused write leaves the file as it was", _read(env["CUA_MCP_POLICY"]) == before)
    code, answer = manage(env, "policy-set", dict(stored, browser={"read": ["https://GitHub.com/x"]}))
    check("policy-set stores a good one and reports it normalised",
          code == 0 and ((answer.get("policy") or {}).get("browser") or {}).get("read")
          == ["github.com"], answer)
    write_policy(env, args)
    code, status = manage(env, "status")
    check("status reports without starting anything",
          code == 0 and status.get("policyMode") == "open" and "bridge" not in status, status)
    code, listed = manage(env, "approvals")
    check("approvals lists what is remembered", code == 0
          and isinstance(listed.get("approvals"), list), listed)
    code, answer = manage(env, "approval-revoke", {"keys": ["smoke:never-approved"]})
    check("approval-revoke answers for a key that is not there",
          code == 0 and answer.get("removed") == [], answer)
    code, runtime = manage(env, "vendor")
    in_use = [entry["path"] for entry in runtime.get("candidates") or [] if entry.get("usable")]
    check("vendor reports the runtime in use and where another would go",
          code == 0 and runtime.get("home") and runtime.get("inUse") in in_use + [None]
          and isinstance(runtime.get("verified"), list) and "previous" in runtime
          and set(runtime.get("service") or {}) == {"path", "name", "version", "build"}, runtime)
    check("status says who draws the approval dialog",
          str(status.get("approvalDialog")) == "osascript"
          or str(status.get("approvalDialog")).endswith("/CUAConsole"), status.get("approvalDialog"))
    plugin = str(status.get("browserPlugin"))
    check("status tells an installed browser plugin by its extension host",
          isinstance(status.get("browserHosts"), int)
          and (status.get("browserPluginVersion") is None) == plugin.startswith("(")
          and (plugin.startswith("(")
               or os.path.isdir(os.path.join(plugin, "extension-host"))),
          (plugin, status.get("browserPluginVersion"), status.get("browserHosts")))
    # Which browsers those hosts belong to: names only, and never more than hosts.
    apps = status.get("browserApps")
    check("status names the browsers whose extension is connected",
          isinstance(apps, list) and all(isinstance(name, str) and name for name in apps)
          and len(apps) <= status.get("browserHosts", 0), apps)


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


def check_cli_preflight(env):
    """The check connects for real, so the service it started has a client to see leave."""
    from lib import guard
    ran = run_cli(env, "--preflight", timeout=120)
    said = ran.stdout.decode("utf-8", "replace")
    check("--preflight goes through the bridge and the app-server",
          ran.returncode == 0 and "bridge         running" in said
          and "app_server     reachable" in said, said[-400:])
    deadline = time.time() + 5
    while guard.service_pids() and time.time() < deadline:
        time.sleep(0.2)
    check("and leaves no service running behind it", not guard.service_pids(), guard.service_pids())


def service_idle(seconds=10):
    """True once no service instance is left (it goes when its last client has)."""
    from lib import guard
    end = time.time() + seconds
    while guard.service_pids() and time.time() < end:
        time.sleep(0.2)
    return not guard.service_pids()


def check_cli_start_asked_again(env):
    """launchd does nothing with a kickstart for a job it still counts as running, as it
    does one that is just exiting. What that leaves is a wait for a service nobody is
    starting, so the wait has to notice and ask again, well before the grace runs out."""
    from lib import guard
    service_idle()
    said, started = [], time.time()
    # No start is asked for first: the same as one launchd did not act on.
    up = guard.wait_for_socket(guard.STARTUP_GRACE_S, asked=True, log=said.append)
    took = time.time() - started
    # A client comes and goes, and the service with it.
    run_cli(env, "--preflight", timeout=120)
    check("a start launchd did not act on is asked for again (up after %.1f s)" % took,
          up and took < 3 and len(said) == 1, (up, round(took, 2), said))


def check_cli_status(env):
    status = run_cli(env, "--call", "computer_use_status", "--json", "{}")
    try:
        payload = json.loads(status.stdout.decode())
        check("--call computer_use_status succeeds", not payload.get("isError"), payload)
        check("--call exits 0 on success", status.returncode == 0, status.returncode)
        detail = json.loads(payload["content"][0]["text"])
        check("status names the runtime in use", str(detail.get("vendorDir", "(")).startswith("/"),
              detail.get("vendorDir"))
    except Exception as exc:
        check("--call returns JSON", False, exc)


def check_cli_list_apps(env, trace):
    """One `--call list_apps`: it must return apps and grow the stand-in's trace,
    which proves the service got its `codex app-server` from this project."""
    before = _line_count(trace)
    apps = run_cli(env, "--call", "list_apps", "--json", "{}")
    after = _line_count(trace)
    check("the bundled stand-in served the request (trace grew)", after > before,
          "%d -> %d in %s" % (before, after, trace))
    try:
        payload = json.loads(apps.stdout.decode())
        listed = json.loads(payload["content"][0]["text"])
        check("--call list_apps returns apps", isinstance(listed, list) and listed,
              len(listed) if isinstance(listed, list) else payload)
    except Exception as exc:
        check("--call list_apps returns JSON", False, exc)


def check_console():
    """The console app must build, and drive the engine's --manage the way it does live."""
    print("== CUA Console (app/)")
    if not LAUNCHER.endswith(".py"):
        print("      (the launcher is not cua.py, which the console runs with Python; skipped)")
        return
    package = os.path.join(ROOT, "app")
    try:
        built = subprocess.run(["swift", "build", "--package-path", package],
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=900)
    except OSError as exc:
        print("      (no Swift toolchain: %s; skipped)" % exc)
        return
    if not check("the app builds", built.returncode == 0, built.stdout.decode("utf-8")[-300:]):
        return
    state = tempfile.mkdtemp(prefix="cua-console-")
    try:
        with open(os.path.join(state, "approvals.json"), "w", encoding="utf-8") as fh:
            # Temporary ones: an "accepted" would be moved onto the lists at once.
            later = {"until": int(time.time()) + 3600}
            json.dump({"browser:read:example.com": later, "browser:write:example.org": later,
                       "com.apple.Preview": later}, fh)
        clean = {key: value for key, value in os.environ.items()
                 if not key.startswith(("CUA_", "CODEX_"))}
        console = os.path.join(package, ".build", "debug", "CUAConsole")
        ran = subprocess.run([console, "--selftest"],
                             env=dict(clean, CUA_MCP_STATE_DIR=state, CUA_CONSOLE_ENGINE=LAUNCHER),
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=180)
        said = ran.stdout.decode("utf-8")
        check("it saves, is refused a bad policy, revokes and promotes, all through --manage",
              ran.returncode == 0 and "selftest passed" in said
              and "moved onto the allow list" in said and "moved onto its list" in said, said[-400:])
        # A request it cannot read must end the prompt at once, with no window and no
        # answer: that is what sends the engine to its system dialog.
        asked = subprocess.run([console, "--approve"], input=b"not a request", env=clean,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        check("the approval prompt gives no answer to a request it cannot read",
              asked.returncode != 0 and asked.stdout == b"", (asked.returncode, asked.stdout))
    finally:
        shutil.rmtree(state, ignore_errors=True)


def summary():
    print()
    if failures:
        print("%d check(s) failed: %s" % (len(failures), ", ".join(failures)))
        return 1
    print("all checks passed")
    return 0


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
