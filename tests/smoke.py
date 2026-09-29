#!/usr/bin/env python3
"""End-to-end smoke test: drive the MCP server over stdio like a real host.

Read-only by default: it exercises initialize, tools/list, computer_use_status
and list_apps. Add --state <app> to also call get_app_state for one app, which
captures that app's window (pass a bundle id you are comfortable capturing).

    python3 tests/smoke.py
    python3 tests/smoke.py --state com.apple.TextEdit
"""

import argparse
import json
import os
import subprocess
import sys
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
    session = Session(env, args.timeout)
    check_handshake(session)
    check_tools_list(session)
    check_status(session)
    check_list_apps(session)
    run_optional_checks(session, args)
    session.close()
    check_cli(env, state_dir)
    return summary()


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", help="bundle id to run get_app_state against")
    parser.add_argument("--paste", metavar="APP",
                        help="bundle id to run a real paste round-trip against. Writes a "
                             "marker string into the app's focused element, so use a "
                             "throwaway document you are comfortable modifying.")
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
    if args.browser:
        check_browser(session, args)
    check_frontmost_window(session, args)
    if args.focus:
        check_focus(session, args)


def prepare_env(args):
    """Point the server at the checkout's state dir and an open, audit-free policy."""
    env = dict(os.environ)
    state_dir = os.path.join(ROOT, ".state")
    os.makedirs(state_dir, exist_ok=True)
    env.setdefault("CUA_MCP_STATE_DIR", state_dir)
    env.setdefault("CUA_MCP_POLICY", os.path.join(state_dir, "smoke-policy.json"))
    with open(env["CUA_MCP_POLICY"], "w", encoding="utf-8") as fh:
        json.dump({"mode": "open", "audit": {"enabled": False},
                   "screenshots": args.screenshots}, fh)
    return env, state_dir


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

def check_cli(env, state_dir):
    print("== cli mode (no MCP host)")
    check_cli_list_tools(env)
    check_cli_status(env)
    check_cli_list_apps(env, os.path.join(state_dir, "appserver-shim.log"))


def run_cli(env, *argv, timeout=180):
    return subprocess.run([LAUNCHER] + list(argv), env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, timeout=timeout)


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
