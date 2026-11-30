#!/usr/bin/env python3
"""End-to-end smoke test: drive `cua` over stdio like a real host.

Read-only by default: it exercises initialize, tools/list, computer_use_status
and list_apps over MCP, then the CLI both ways (one process per call, and through
its daemon). Add --state <app> to also call get_app_state for one app, which
captures that app's window (pass a bundle id you are comfortable capturing), and
--type <app> to type a matrix of texts into a throwaway document.

    python3 tests/smoke.py
    python3 tests/smoke.py --offline            (what needs no service: CI runs this)
    python3 tests/smoke.py --offline --cua "$NAT"
    python3 tests/smoke.py --state com.apple.TextEdit
    python3 tests/smoke.py --type com.apple.TextEdit
"""

import argparse
import base64
import ctypes
import hashlib
import json
import math
import os
import platform
import plistlib
import re
import shlex
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SKILL = os.path.join(ROOT, "skill", "codex-computer-use")
# Recorded reference answers that the offline checks replay against.
REFERENCE_DIR = os.path.join(HERE, "reference")

# Leave no bytecode anywhere.
sys.dont_write_bytecode = True


EXPECTED_TOOLS = ["list_apps", "get_app_state", "click", "type_text", "paste", "press_key",
                  "scroll", "drag", "set_value", "select_text",
                  "perform_secondary_action", "computer_use_status",
                  "browser_status", "browser_tabs", "browser_tab_context",
                  "browser_claim_tab", "browser_release", "browser_navigate",
                  "browser_click", "frontmost_window", "focus_app"]

# Fixed protocol names and constants used to build inputs for the Swift engine
# without importing the Python engine in replay mode.
IPC_LIST_APPS = "ComputerUseIPCListAppsRequest"
IPC_GET_SKYSHOT = "ComputerUseIPCAppGetSkyshotRequest"
IPC_PERFORM_ACTION = "ComputerUseIPCAppPerformActionRequest"
IPC_FRONTMOST_WINDOW = "ComputerUseIPCFrontmostWindowRequest"
BROWSER_HOST_HINT = ("no Chrome extension host is running. Start Chrome (or another supported "
                     "Chromium browser) with the Codex/ChatGPT extension installed and open its "
                     "side panel, then retry.")
AGENT_LABEL = "com.codex-computer-use.bridge"
LEGACY_AGENT_LABELS = ("com.codex-computer-use-mcp.bridge",)
FEED_URL = "https://persistent.oaistatic.com/codex-app-prod/appcast.xml"
SPARKLE_PUBKEY_B64 = "mNfr1v9t63BfgDtlw4C8lRvSY6uMggIXABDOCi3tS6k="
SPARKLE_NS = "http://www.andymatuschak.org/xml-namespaces/sparkle"
VERIFIED_LATEST_VERSION = "26.1120.50957"
VENDOR_USER_AGENT = "codex-computer-use/1.0.0 (vendor fetcher)"

# How many spilled screenshots the smoke policy keeps (the default, 50, takes too long).
SCREENSHOTS_KEPT = 3
# A CLI call that starts the service pays launchd's one-second throttle when it follows
# another closely: about 1.6 s. Ten seconds was the price before the throttle was set.
CLI_CALL_LIMIT_S = 2.0
# A call through the daemon finds the bridge open: about 0.1 s.
DAEMON_CALL_LIMIT_S = 0.5
# sun_path holds 104 bytes; a state directory deeper than this cannot have a daemon.
SOCKET_PATH_MAX = 103

PASS, FAIL, BLESSED = "\033[32mPASS\033[0m", "\033[31mFAIL\033[0m", "\033[33mBLESSED\033[0m"
failures = []


def check(label, condition, detail=""):
    print("  [%s] %s%s" % (PASS if condition else FAIL, label,
                           "" if condition else "  <- " + str(detail)[:300]))
    if not condition:
        failures.append(label)
    return condition


def check_blessed(label, keys):
    """Report a difference that --bless accepted and wrote back to tests/reference/."""
    names = ", ".join(keys) if isinstance(keys, (list, tuple)) else str(keys)
    print("  [%s] %s  (key: %s)" % (BLESSED, label, names))
    return True


class Session(object):
    """The server under test, spoken to over stdio like a real MCP host."""

    def __init__(self, env, timeout, program=None):
        self.timeout = timeout
        self.replies = {}
        self.proc = subprocess.Popen(program or list(PROGRAM), stdin=subprocess.PIPE,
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


def resolve_cua(args):
    """Locate the `cua` binary: --cua, then $CUA_BIN, then `swift build --show-bin-path`."""
    if args.cua:
        return args.cua
    env_bin = os.environ.get("CUA_BIN", "")
    if env_bin:
        return env_bin
    try:
        done = subprocess.run(
            ["swift", "build", "--package-path", os.path.join(ROOT, "app"),
             "-c", "release", "--show-bin-path"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=30)
        if done.returncode == 0:
            bin_dir = done.stdout.decode("utf-8", "replace").strip()
            if bin_dir:
                candidate = os.path.join(bin_dir, "cua")
                if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                    return candidate
    except OSError:
        pass
    return None


def main():
    args = parse_args()
    os.environ["TZ"] = REFERENCE_ZONE
    time.tzset()
    cua = resolve_cua(args)
    if not cua:
        print("cua binary not found: pass --cua CUA, set CUA_BIN, or build app/ in release mode",
              file=sys.stderr)
        return 2
    PROGRAM[:] = [cua]
    check_layout()
    check_launcher(cua)
    check_installer()
    check_host_guard(cua)
    check_native(cua, mode="bless" if args.bless else "replay")
    if not args.no_http:
        check_http_transport(cua)
    if args.offline:
        return summary()
    env, state_dir = prepare_env(args)
    session = Session(env, args.timeout, program=[cua])
    check_handshake(session)
    check_tools_list(session)
    check_status(session)
    check_list_apps(session)
    run_optional_checks(session, env, args)
    session.close()
    check("told to stop, it leaves with the status a shell expects",
          session.proc.returncode == 128 + signal.SIGTERM, session.proc.returncode)
    check_cli(env, state_dir, args)
    if args.console:
        check_console(cua)
    return summary()


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("--offline", action="store_true",
                        help="only the checks that need neither the service nor the "
                             "runtime: what a machine without them (CI) can run")
    parser.add_argument("--cua", metavar="CUA",
                        help="path to the built `cua` binary (default: $CUA_BIN, else the "
                             "release build under app/)")
    parser.add_argument("--bless", action="store_true",
                        help="replay against tests/reference/*.json, accepting answers that "
                             "differ and writing them back into the record")
    parser.add_argument("--no-http", action="store_true",
                        help="skip the tests/http_transport.py section during offline checks")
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

def _folder_snapshot(root):
    """Map of relative path -> (kind, ...) for everything under root."""
    snap = {}
    for folder, dirs, files in os.walk(root):
        dirs.sort()
        files.sort()
        for name in dirs + files:
            full = os.path.join(folder, name)
            rel = os.path.relpath(full, root)
            if os.path.islink(full):
                snap[rel] = ("link", os.readlink(full))
            elif os.path.isdir(full):
                snap[rel] = ("dir",)
            else:
                st = os.lstat(full)
                snap[rel] = ("file", stat.S_IMODE(st.st_mode), _read(full))
    return snap


def check_layout():
    """The skill folder is text-only: bin/cua, SKILL.md and reference/, nothing built."""
    print("== the skill folder layout (offline)")
    top = sorted(name for name in os.listdir(SKILL) if name != ".DS_Store")
    bin_dir = os.path.join(SKILL, "bin")
    bin_entries = sorted(os.listdir(bin_dir)) if os.path.isdir(bin_dir) else []
    check("the skill folder holds exactly bin/cua, SKILL.md and reference/",
          top == ["SKILL.md", "bin", "reference"] and bin_entries == ["cua"]
          and os.path.isfile(os.path.join(SKILL, "SKILL.md"))
          and os.path.isdir(os.path.join(SKILL, "reference")),
          (top, bin_entries))

    all_files = sorted(os.path.join(folder, name)
                       for folder, _, names in os.walk(SKILL) for name in names)
    bytecode = [p for p in all_files if p.endswith(".pyc") or "__pycache__" in p.split(os.sep)]
    py_files = [p for p in all_files if p.endswith(".py")]
    file_out = ""
    if all_files:
        file_out = subprocess.run(
            ["/usr/bin/file", "--"] + all_files,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=30).stdout.decode("utf-8", "replace")
    check("the skill folder holds no binary, no Python files and no bytecode",
          not bytecode and not py_files and "Mach-O" not in file_out,
          (bytecode, py_files, file_out if "Mach-O" in file_out else ""))

    before = _folder_snapshot(SKILL)
    work = tempfile.mkdtemp(prefix="cua-layout-")
    try:
        fake = os.path.join(work, "fake-cua")
        _put(fake, "#!/bin/sh\nprintf 'ok\\n'\n", 0o755)
        ran = subprocess.run(
            [os.path.join(SKILL, "bin", "cua"), "--version"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=dict(os.environ, CUA_BIN=fake), timeout=30)
        after = _folder_snapshot(SKILL)
        check("running the launcher with a fake engine leaves the skill folder byte-identical",
              ran.returncode == 0 and ran.stdout == b"ok\n" and after == before,
              (ran.returncode, ran.stdout, set(after) ^ set(before)))
    finally:
        shutil.rmtree(work, ignore_errors=True)


FAKE_CUA_SCRIPT = """#!%(python)s -B
import json, os, sys
print(json.dumps({
    "self": os.path.realpath(__file__),
    "argv": sys.argv[1:],
    "stdin": sys.stdin.read(),
    "cwd": os.getcwd(),
    "env": {k: os.environ.get(k) for k in ("app", "dir", "bin", "KEEP_ME")},
    "pid": os.getpid(),
}))
sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
"""


def check_launcher(cua):
    """The POSIX sh launcher in skill/codex-computer-use/bin/cua."""
    print("== the skill launcher (offline)")
    launcher = os.path.join(SKILL, "bin", "cua")
    mode = stat.S_IMODE(os.lstat(launcher).st_mode)
    sh_ok = subprocess.run(["/bin/sh", "-n", launcher], stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=15)
    dash_ok = True
    if os.path.isfile("/bin/dash") and os.access("/bin/dash", os.X_OK):
        dash_res = subprocess.run(["/bin/dash", "-n", launcher], stdin=subprocess.DEVNULL,
                                  capture_output=True, timeout=15)
        dash_ok = dash_res.returncode == 0
    check("bin/cua is mode 0755 and passes sh -n and dash -n",
          mode == 0o755 and sh_ok.returncode == 0 and dash_ok,
          (oct(mode), sh_ok.stderr, dash_ok))

    work = tempfile.mkdtemp(prefix="cua-launcher-")
    skill_before = _folder_snapshot(SKILL)
    try:
        fake_src = FAKE_CUA_SCRIPT % {"python": sys.executable}

        def make_fake(path, executable=True):
            _put(path, fake_src, 0o755 if executable else 0o644)
            return os.path.realpath(path)

        # Fake engines: override, bundle, and ~/Applications
        override_path = os.path.join(work, "override 'dir'", "my cua")
        override_real = make_fake(override_path)

        home_dir = os.path.join(work, "home 'one'")
        home_app_bin = os.path.join(home_dir, "Applications", "CUA Console.app",
                                    "Contents", "MacOS", "cua")
        home_app_real = make_fake(home_app_bin)

        empty_home = os.path.join(work, "empty home")
        os.makedirs(empty_home)

        bundle_app = os.path.join(work, "My 'Test' App.app")
        bundle_bin_path = os.path.join(bundle_app, "Contents", "MacOS", "cua")
        bundle_bin_real = make_fake(bundle_bin_path)
        bundle_skill = os.path.join(bundle_app, "Contents", "Resources", "skill", "codex-computer-use")
        bundle_launcher = os.path.join(bundle_skill, "bin", "cua")
        os.makedirs(os.path.dirname(bundle_launcher))
        shutil.copy2(launcher, bundle_launcher)

        # Symlinked skill folder pointing into the fake bundle
        linked_skill = os.path.join(work, "linked skills", "codex-computer-use")
        os.makedirs(os.path.dirname(linked_skill))
        os.symlink(bundle_skill, linked_skill)
        linked_launcher = os.path.join(linked_skill, "bin", "cua")

        # Fake bundle without an executable Contents/MacOS/cua
        no_bin_app = os.path.join(work, "NoBin.app")
        no_bin_launcher = os.path.join(no_bin_app, "Contents", "Resources", "skill",
                                       "codex-computer-use", "bin", "cua")
        os.makedirs(os.path.dirname(no_bin_launcher))
        shutil.copy2(launcher, no_bin_launcher)

        not_exec = os.path.join(work, "not-exec")
        make_fake(not_exec, executable=False)
        a_dir = os.path.join(work, "a-dir")
        os.makedirs(a_dir)

        home_before = _folder_snapshot(home_dir)
        empty_home_before = _folder_snapshot(empty_home)

        def base_env(home_val, cua_bin=None, extra=None):
            env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}
            if home_val is not None:
                env["HOME"] = home_val
            if cua_bin is not None:
                env["CUA_BIN"] = cua_bin
            if extra:
                env.update(extra)
            return env

        def invoke(cmd, env, cwd=None, stdin_bytes=b""):
            return subprocess.run(cmd, cwd=cwd, env=env, input=stdin_bytes,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)

        # Rule 1: CUA_BIN set and valid beats bundle and ~/Applications
        r = invoke([bundle_launcher, "arg1"], base_env(home_dir, cua_bin=override_path))
        got = json.loads(r.stdout.decode("utf-8")) if r.returncode == 0 and r.stdout else {}
        check("launcher rule 1: valid CUA_BIN runs that binary ahead of bundle and ~/Applications",
              r.returncode == 0 and r.stderr == b"" and got.get("self") == override_real
              and got.get("argv") == ["arg1"], (r.returncode, r.stderr, got))

        # Rule 1 negative: missing, directory, non-executable file all fail 127 without falling through
        bad_ok = True
        bad_detail = None
        for bad in (os.path.join(work, "missing"), a_dir, not_exec):
            r = invoke([bundle_launcher], base_env(home_dir, cua_bin=bad))
            want_err = ("codex-computer-use: CUA_BIN is not an executable file: %s\n" % bad).encode("utf-8")
            if r.returncode != 127 or r.stdout != b"" or r.stderr != want_err:
                bad_ok = False
                bad_detail = (bad, r.returncode, r.stdout, r.stderr)
                break
        check("launcher rule 1: bad CUA_BIN (missing, directory, non-executable) exits 127 without falling through",
              bad_ok, bad_detail)

        # A CUA_BIN without a slash is a file in the working directory, never a command on PATH
        bare_dir = os.path.join(work, "bare")
        bare_real = make_fake(os.path.join(bare_dir, "mycua"))
        make_fake(os.path.join(bare_dir, "-n"))
        decoy_dir = os.path.join(work, "decoy")
        _put(os.path.join(decoy_dir, "mycua"), "#!/bin/sh\nprintf 'decoy\\n'\n", 0o755)
        decoy_env = dict(base_env(home_dir, cua_bin="mycua"), PATH=decoy_dir + ":/usr/bin:/bin")
        r_bare = invoke([bundle_launcher, "x"], decoy_env, cwd=bare_dir)
        g_bare = json.loads(r_bare.stdout.decode("utf-8")) if r_bare.returncode == 0 and r_bare.stdout[:1] == b"{" else {}
        r_dash = invoke([bundle_launcher, "x"], base_env(home_dir, cua_bin="-n"), cwd=bare_dir)
        r_gone = invoke([bundle_launcher], decoy_env, cwd=work)
        check("launcher rule 1: a CUA_BIN without a slash is a file in the working directory, not a command on PATH",
              g_bare.get("self") == bare_real and g_bare.get("argv") == ["x"]
              and r_dash.returncode == 0 and r_dash.stdout[:1] == b"{"
              and r_gone.returncode == 127 and r_gone.stdout == b""
              and r_gone.stderr == b"codex-computer-use: CUA_BIN is not an executable file: mycua\n",
              (r_bare.returncode, r_bare.stdout, r_bare.stderr, r_dash.returncode, r_dash.stderr,
               r_gone.returncode, r_gone.stderr))

        # Empty CUA_BIN is treated as unset
        r = invoke([bundle_launcher], base_env(home_dir, cua_bin=""))
        got = json.loads(r.stdout.decode("utf-8")) if r.returncode == 0 and r.stdout else {}
        check("launcher rule 1: empty CUA_BIN falls through to normal lookup",
              r.returncode == 0 and got.get("self") == bundle_bin_real, (r.returncode, got))

        # Rule 2: copy inside a fake .app tree (direct, via linked folder, via relative $0, under sh & dash)
        r_direct = invoke([bundle_launcher], base_env(home_dir))
        r_linked = invoke([linked_launcher], base_env(home_dir))
        r_rel = invoke(["./linked skills/codex-computer-use/bin/cua"], base_env(home_dir), cwd=work)
        r_rel_bundle = invoke(["My 'Test' App.app/Contents/Resources/skill/codex-computer-use/bin/cua"],
                              base_env(home_dir), cwd=work)
        shells_ok = True
        for sh_path in ("/bin/sh", "/bin/dash"):
            if os.path.isfile(sh_path) and os.access(sh_path, os.X_OK):
                rs = invoke([sh_path, linked_launcher], base_env(home_dir))
                gs = json.loads(rs.stdout.decode("utf-8")) if rs.returncode == 0 and rs.stdout else {}
                if rs.returncode != 0 or gs.get("self") != bundle_bin_real:
                    shells_ok = False
        parsed_r2 = [json.loads(x.stdout.decode("utf-8")) if x.returncode == 0 and x.stdout else {}
                     for x in (r_direct, r_linked, r_rel, r_rel_bundle)]
        check("launcher rule 2: bundled skill (direct, symlinked folder, relative $0, sh & dash) runs bundle's own cua",
              all(x.returncode == 0 and g.get("self") == bundle_bin_real
                  for x, g in zip((r_direct, r_linked, r_rel, r_rel_bundle), parsed_r2))
              and parsed_r2[2].get("cwd") == os.path.realpath(work) and shells_ok,
              (parsed_r2, shells_ok))

        # Rule 2 fallback & Rule 3: bundle without Contents/MacOS/cua and standalone launcher fall through to ~/Applications
        r_nobin = invoke([no_bin_launcher], base_env(home_dir))
        r_repo = invoke([launcher], base_env(home_dir))
        g_nobin = json.loads(r_nobin.stdout.decode("utf-8")) if r_nobin.returncode == 0 and r_nobin.stdout else {}
        g_repo = json.loads(r_repo.stdout.decode("utf-8")) if r_repo.returncode == 0 and r_repo.stdout else {}
        check("launcher rule 3: falls through to $HOME/Applications/CUA Console.app/Contents/MacOS/cua",
              r_nobin.returncode == 0 and g_nobin.get("self") == home_app_real
              and r_repo.returncode == 0 and g_repo.get("self") == home_app_real,
              (g_nobin, g_repo))

        # Rule 3 & 4: none installed (and HOME unset/empty skipped)
        sys_app = "/Applications/CUA Console.app/Contents/MacOS/cua"
        if os.path.isfile(sys_app) and os.access(sys_app, os.X_OK):
            print("      (/Applications/CUA Console.app is installed on this Mac; skipping 'none found' launcher check)")
        else:
            want_none = (b"codex-computer-use: CUA Console.app is not installed "
                         b"(looked in ~/Applications and /Applications). "
                         b"Install it, or set CUA_BIN to a cua binary.\n")
            r_empty_home = invoke([launcher], base_env(empty_home))
            r_blank_home = invoke([launcher], base_env(""))
            r_unset_home = invoke([launcher], base_env(None))
            check("launcher rules 3 & 4: none found (empty HOME, blank HOME, unset HOME) exits 127 with exact message",
                  all(x.returncode == 127 and x.stdout == b"" and x.stderr == want_none
                      for x in (r_empty_home, r_blank_home, r_unset_home)),
                  [(x.returncode, x.stdout, x.stderr) for x in (r_empty_home, r_blank_home, r_unset_home)])

        # Rule 5: argv, stdin, exit status, environment pass-through, and zero writes
        tricky_args = ["plain", "two words", "it's", 'say "hi"', "", "line1\nline2", "-n", "--", "a\\nb"]
        tricky_stdin = "first line\n'quoted' \"x\"\nback\\slash\nutf8: é\n".encode("utf-8")
        r_pass = invoke([launcher] + tricky_args,
                        base_env(home_dir, extra={"FAKE_EXIT": "42", "app": "keep-app",
                                                  "dir": "keep-dir", "bin": "keep-bin", "KEEP_ME": "yes"}),
                        cwd=work, stdin_bytes=tricky_stdin)
        g_pass = json.loads(r_pass.stdout.decode("utf-8")) if r_pass.stdout else {}
        check("launcher rule 5: argv (spaces, quotes, empty, newline), stdin, exit code and env pass through untouched",
              r_pass.returncode == 42 and r_pass.stderr == b""
              and g_pass.get("argv") == tricky_args
              and g_pass.get("stdin").encode("utf-8") == tricky_stdin
              and g_pass.get("cwd") == os.path.realpath(work)
              and g_pass.get("env") == {"app": "keep-app", "dir": "keep-dir",
                                        "bin": "keep-bin", "KEEP_ME": "yes"},
              (r_pass.returncode, r_pass.stderr, g_pass))

        # exec, not a child: a host's signals and its wait reach the engine itself.
        took_place = True
        for sh_path in ("/bin/sh", "/bin/dash"):
            if os.path.isfile(sh_path) and os.access(sh_path, os.X_OK):
                proc = subprocess.Popen([sh_path, launcher], env=base_env(home_dir), stdin=subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                out = proc.communicate(timeout=30)[0]
                seen = json.loads(out.decode("utf-8")) if proc.returncode == 0 and out else {}
                took_place = took_place and seen.get("pid") == proc.pid
        check("launcher rule 5: the engine takes the launcher's place, in the same process (sh & dash)", took_place)

        check("launcher writes nothing under the skill folder or scratch homes",
              _folder_snapshot(SKILL) == skill_before
              and _folder_snapshot(home_dir) == home_before
              and _folder_snapshot(empty_home) == empty_home_before)

        # Real binary: exec makes Config.entry the binary itself, not the launcher script;
        # inside an app bundle, Dialog.consoleBundles finds that bundle's own console first.
        if os.path.isfile(cua) and os.access(cua, os.X_OK):
            cua_real = os.path.realpath(cua)
            r_real = invoke([launcher, "--debug-dump", "http-agent-plist"],
                            base_env(empty_home, cua_bin=cua,
                                     extra={"CUA_MCP_STATE_DIR": os.path.join(work, "real-state")}))
            try:
                plist_out = json.loads(r_real.stdout.decode("utf-8")).get("plist", "")
                prog0 = plistlib.loads(plist_out.encode("utf-8")).get("ProgramArguments", [""])[0]
            except (ValueError, KeyError, IndexError):
                prog0 = ""
            check("launcher execs the real cua binary so Config.entry names the binary, not bin/cua",
                  r_real.returncode == 0 and prog0 != "" and os.path.realpath(prog0) == cua_real
                  and os.path.realpath(prog0) != os.path.realpath(launcher),
                  (r_real.returncode, prog0, cua_real))

            real_bundle = os.path.join(work, "Real Bundle.app")
            real_bundle_cua = os.path.join(real_bundle, "Contents", "MacOS", "cua")
            real_bundle_console = os.path.join(real_bundle, "Contents", "MacOS", "CUAConsole")
            real_bundle_launcher = os.path.join(real_bundle, "Contents", "Resources", "skill",
                                                "codex-computer-use", "bin", "cua")
            os.makedirs(os.path.dirname(real_bundle_cua))
            os.makedirs(os.path.dirname(real_bundle_launcher))
            shutil.copy2(cua, real_bundle_cua)
            _put(real_bundle_console, "#!/bin/sh\nexit 0\n", 0o755)
            with open(os.path.join(real_bundle, "Contents", "Info.plist"), "wb") as fh:
                plistlib.dump({"CFBundleIdentifier": CONSOLE, "CFBundleExecutable": "CUAConsole",
                               "CUAApprovalPrompt": 1}, fh)
            shutil.copy2(launcher, real_bundle_launcher)

            # Put a valid competing CUA Console.app in scratch HOME/Applications to prove
            # the bundled cua prefers its own bundle's console first.
            competing_home = os.path.join(work, "competing-home")
            competing_app = os.path.join(competing_home, "Applications", "CUA Console.app")
            os.makedirs(os.path.join(competing_app, "Contents", "MacOS"))
            _put(os.path.join(competing_app, "Contents", "MacOS", "CUAConsole"), "#!/bin/sh\nexit 0\n", 0o755)
            with open(os.path.join(competing_app, "Contents", "Info.plist"), "wb") as fh:
                plistlib.dump({"CFBundleIdentifier": CONSOLE, "CFBundleExecutable": "CUAConsole",
                               "CUAApprovalPrompt": 1}, fh)

            bundle_state = os.path.join(work, "bundle-state")
            r_bplist = invoke([real_bundle_launcher, "--debug-dump", "http-agent-plist"],
                              base_env(competing_home, extra={"CUA_MCP_STATE_DIR": bundle_state}))
            r_bstat = invoke([real_bundle_launcher, "--manage", "status"],
                             base_env(competing_home, extra={"CUA_MCP_STATE_DIR": bundle_state}))
            try:
                b_plist = json.loads(r_bplist.stdout.decode("utf-8")).get("plist", "")
                b_prog0 = plistlib.loads(b_plist.encode("utf-8")).get("ProgramArguments", [""])[0]
            except (ValueError, KeyError, IndexError):
                b_prog0 = ""
            try:
                b_stat = json.loads(r_bstat.stdout.decode("utf-8"))
            except ValueError:
                b_stat = {}
            dialog = b_stat.get("approvalDialog") or ""
            check("a bundled cua started via its skill launcher names itself and finds its own console first",
                  r_bplist.returncode == 0 and b_prog0 != ""
                  and os.path.realpath(b_prog0) == os.path.realpath(real_bundle_cua)
                  and r_bstat.returncode == 0 and dialog != ""
                  and os.path.realpath(dialog) == os.path.realpath(real_bundle_console),
                  (r_bplist.returncode, b_prog0, r_bstat.returncode, dialog))
    finally:
        shutil.rmtree(work, ignore_errors=True)


def check_installer():
    """tools/install.sh against releases laid out in a scratch folder (file://).

    Every run either names its destination or is given a release that must be refused
    and a PATH on which whatever writes outside the scratch folder fails, so nothing
    here can reach the real /Applications."""
    print("== the installer (offline)")
    script = os.path.join(ROOT, "tools", "install.sh")
    mode = stat.S_IMODE(os.lstat(script).st_mode)
    shells = [sh_path for sh_path in ("/bin/sh", "/bin/dash") if os.access(sh_path, os.X_OK)]
    syntax = [subprocess.run([sh_path, "-n", script], stdin=subprocess.DEVNULL,
                             capture_output=True, timeout=15).returncode for sh_path in shells]
    check("tools/install.sh is mode 0755 and passes sh -n and dash -n",
          mode == 0o755 and len(shells) == 2 and not any(syntax), (oct(mode), shells, syntax))

    app_name = "CUA Console.app"
    system_path = "/usr/bin:/bin:/usr/sbin:/sbin"
    work = os.path.realpath(tempfile.mkdtemp(prefix="cua-install-"))
    aside = os.path.realpath(tempfile.mkdtemp(prefix="cua-install-notes-"))
    stand_ins = []
    try:
        def make_app(parent, mark, version, name=app_name):
            app = os.path.join(parent, name)
            _put(os.path.join(app, "Contents", "MacOS", "cua"), "#!/bin/sh\necho %s\n" % mark, 0o755)
            _put(os.path.join(app, "Contents", "MacOS", "CUAConsole"), "#!/bin/sh\n", 0o755)
            _put(os.path.join(app, "Contents", "Resources", "note.txt"), mark + "\n")
            with open(os.path.join(app, "Contents", "Info.plist"), "wb") as fh:
                plistlib.dump({"CFBundleShortVersionString": version}, fh)
            return app

        def publish(folder, app, digest=None, line="%s  CUA-Console.zip\n"):
            os.makedirs(folder)
            archive = os.path.join(folder, "CUA-Console.zip")
            subprocess.run(["/usr/bin/ditto", "-c", "-k", "--sequesterRsrc", "--keepParent", app, archive],
                           stdin=subprocess.DEVNULL, check=True, timeout=60)
            if digest is None:
                digest = hashlib.sha256(_read(archive)).hexdigest()
            with open(archive + ".sha256", "wb") as fh:
                fh.write((line % digest).encode("utf-8"))
            return digest

        # Laid out as GitHub lays releases out: latest/download and download/<tag>.
        good = os.path.join(work, "releases")
        latest_app = make_app(os.path.join(work, "src-latest"), "latest", "9.8.7")
        pinned_app = make_app(os.path.join(work, "src-pinned"), "pinned", "1.2.3")
        publish(os.path.join(good, "latest", "download"), latest_app)
        publish(os.path.join(good, "download", "v1.2.3"), pinned_app)
        # The sum as another tool would write it: capitals, no name, a DOS line end.
        shouted = os.path.join(work, "shouted")
        digest = publish(os.path.join(shouted, "latest", "download"), latest_app)
        with open(os.path.join(shouted, "latest", "download", "CUA-Console.zip.sha256"), "wb") as fh:
            fh.write(digest.upper().encode("ascii") + b"\r\n")
        wrong_sum = os.path.join(work, "wrong-sum")
        publish(os.path.join(wrong_sum, "latest", "download"), latest_app, digest="0" * 64)
        no_sum = os.path.join(work, "no-sum")
        publish(os.path.join(no_sum, "latest", "download"), latest_app, digest="")
        no_app = os.path.join(work, "no-app")
        publish(os.path.join(no_app, "latest", "download"),
                make_app(os.path.join(work, "src-other"), "other", "1.0", name="Other.app"))
        nothing = os.path.join(work, "nothing")
        os.makedirs(nothing)
        # Refused twice over: this one decides where the app would go when nobody says.
        refused = os.path.join(work, "refused")
        publish(os.path.join(refused, "latest", "download"),
                os.path.join(work, "src-other", "Other.app"), digest="0" * 64)

        # The home each run gets holds a copy of its own, so a run that lost track of
        # where it was told to go would land there, never in /Applications.
        home = os.path.join(work, "home")
        home_copy = make_app(os.path.join(home, "Applications"), "mine", "0.1")
        bare_home = os.path.join(work, "bare home")
        scratch = os.path.join(work, "tmp")
        os.makedirs(bare_home)
        os.makedirs(scratch)

        # Commands to put ahead of the real ones. `guard`: nothing is written outside the
        # scratch folder. `offline`: asking for a download leaves a note. `clumsy`: mv
        # fails on the calls it is told to, or does its work and then interrupts the script.
        guard = os.path.join(work, "guard")
        for name in ("mv", "cp", "ditto", "mkdir"):
            _put(os.path.join(guard, name), "#!/bin/sh\nexit 99\n", 0o755)
        for name, real in (("mktemp", "/usr/bin/mktemp"), ("rm", "/bin/rm")):
            _put(os.path.join(guard, name),
                 "#!/bin/sh\ncase \"$*\" in\n    *%s/*) exec %s \"$@\" ;;\nesac\nexit 99\n"
                 % (shlex.quote(scratch), real), 0o755)
        offline = os.path.join(work, "offline")
        asked = os.path.join(aside, "asked")
        _put(os.path.join(offline, "curl"), "#!/bin/sh\necho asked >> %s\nexit 99\n" % shlex.quote(asked), 0o755)
        clumsy = os.path.join(work, "clumsy")
        counted = os.path.join(aside, "moves")
        _put(os.path.join(clumsy, "mv"),
             "#!/bin/sh\n"
             "n=$(cat %(count)s 2>/dev/null || echo 0)\nn=$((n + 1))\necho \"$n\" > %(count)s\n"
             "case \" ${MV_INTERRUPTS:-} \" in *\" $n \"*) /bin/mv \"$@\"; kill -INT \"$PPID\"; exit 0 ;; esac\n"
             "case \" ${MV_FAILS:-} \" in *\" $n \"*) echo 'mv: made to fail' >&2; exit 1 ;; esac\n"
             "exec /bin/mv \"$@\"\n" % {"count": shlex.quote(counted)}, 0o755)

        def install(releases, into=None, args=(), home_dir=home, piped=None, shell="/bin/sh",
                    ahead=None, extra=None):
            env = {"PATH": (ahead + ":" if ahead else "") + system_path, "HOME": home_dir,
                   "TMPDIR": scratch, "CUA_INSTALL_FROM": "file://" + releases}
            if into is not None:
                env["CUA_INSTALL_DIR"] = into
            env.update(extra or {})
            if piped is None:
                cmd, data = [script] + list(args), b""
            else:
                cmd, data = [shell, "-s", "--"] + list(args), piped
            return subprocess.run(cmd, env=env, cwd=work, input=data,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)

        def says(result):
            return (result.returncode, result.stdout.decode("utf-8", "replace"),
                    result.stderr.decode("utf-8", "replace"))

        def runs(app):
            engine = os.path.join(app, "Contents", "MacOS", "cua")
            if not os.access(engine, os.X_OK):
                return None
            done = subprocess.run([engine], stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
            return done.stdout.decode("utf-8", "replace").strip()

        def end(stand_in):
            stand_in.kill()
            stand_in.wait(timeout=5)

        def listed(column, wanted):
            """Whether ps shows a process whose `column` starts with `wanted`, within five seconds."""
            deadline = time.time() + 5
            while time.time() < deadline:
                lines = subprocess.run(["/bin/ps", "-axo", column + "="], stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, timeout=15).stdout.decode("utf-8", "replace")
                if any(line.startswith(wanted) for line in lines.splitlines()):
                    return True
                time.sleep(0.05)
            return False

        source = _read(script)
        into = os.path.join(work, "Apps 'here'")
        installed = os.path.join(into, app_name)
        elsewhere = _folder_snapshot(home)

        # The way the README runs it: the script on standard input.
        r = install(good, into, piped=source)
        check("installer: piped to sh, it puts the latest release where it is told, and only there, and says so",
              says(r) == (0, "installed %s (v9.8.7)\n" % installed, "")
              and os.listdir(into) == [app_name]
              and _folder_snapshot(installed) == _folder_snapshot(latest_app) and runs(installed) == "latest"
              and _folder_snapshot(home) == elsewhere and os.listdir(scratch) == [],
              (says(r), os.listdir(scratch)))

        other = os.path.join(work, "by dash")
        by_dash = says(install(good, other, piped=source, shell="/bin/dash"))
        dash_no = says(install(wrong_sum, other, piped=source, shell="/bin/dash"))
        check("installer: dash runs it to the same end, installing and refusing",
              by_dash == (0, "installed %s (v9.8.7)\n" % os.path.join(other, app_name), "")
              and _folder_snapshot(other) == _folder_snapshot(into)
              and dash_no == (1, "", "install: the download does not match its SHA-256; %s is as it was\n"
                              % os.path.join(other, app_name))
              and _folder_snapshot(other) == _folder_snapshot(into) and os.listdir(scratch) == [],
              (by_dash, dash_no))

        _put(os.path.join(installed, "Contents", "Resources", "left-over.txt"), "old\n")
        r = install(good, into, args=["v1.2.3"])
        check("installer: a named release replaces the copy that was there, whole",
              says(r) == (0, "installed %s (v1.2.3)\n" % installed, "")
              and os.listdir(into) == [app_name]
              and _folder_snapshot(installed) == _folder_snapshot(pinned_app) and runs(installed) == "pinned"
              and _folder_snapshot(home) == elsewhere and os.listdir(scratch) == [],
              (says(r), os.listdir(into), os.listdir(scratch)))

        r = install(shouted, other)
        check("installer: a sum in capitals, with no name after it and a DOS line end, is still read",
              says(r) == (0, "installed %s (v9.8.7)\n" % os.path.join(other, app_name), ""), says(r))

        before = _folder_snapshot(work)
        refusals = []
        for releases, reason in ((wrong_sum, "the download does not match its SHA-256"),
                                 (no_sum, "the download does not match its SHA-256"),
                                 (no_app, "the download does not hold CUA Console.app"),
                                 (nothing, "could not download file://%s/latest/download/CUA-Console.zip" % nothing)):
            for target in (into, os.path.join(work, "not made")):
                code, out, err = says(install(releases, target))
                wanted = "install: %s; %s is as it was\n" % (reason, os.path.join(target, app_name))
                refusals.append((code, out, err.endswith(wanted), err))
        check("installer: a wrong or missing checksum, a wrong archive, a failed download change nothing and say so",
              all(code == 1 and out == "" and ok for code, out, ok, _ in refusals)
              and _folder_snapshot(work) == before, refusals)

        os.chmod(into, 0o555)
        try:
            locked = says(install(good, into))
        finally:
            os.chmod(into, 0o755)
        check("installer: a folder it may not write keeps the copy it has",
              locked[0] == 1 and locked[1] == ""
              and locked[2].endswith("install: could not write in %s; %s is as it was\n" % (into, installed))
              and _folder_snapshot(work) == before, locked)

        nested = [says(install(good, target)) for target in (installed, installed + "/")]
        check("installer: told to go into the app itself, it refuses",
              all(n == (2, "", "install: CUA_INSTALL_DIR is the folder the app goes into, not the app\n")
                  for n in nested) and _folder_snapshot(work) == before, nested)

        usages = [says(install(good, into, args=bad, ahead=offline))
                  for bad in (["1.2.3"], ["v"], ["v1.2.3;x"], ["v1.2\n3"], ["v1.2.3/../.."], ["-x"],
                              ["latest", "v1.2.3"])]
        unasked = not os.path.exists(asked)
        reaches = says(install(good, into, ahead=offline))
        check("installer: anything but one release tag is refused before a download",
              all(u == (2, "", "usage: install.sh [vX.Y.Z]\n") for u in usages)
              and _folder_snapshot(work) == before and unasked and reaches[0] == 1 and os.path.exists(asked),
              (usages, unasked, reaches))

        # Nobody says where: the copy the launcher would run, else /Applications.
        _, _, with_err = says(install(refused, ahead=guard))
        _, _, bare_err = says(install(refused, home_dir=bare_home, ahead=guard))
        system_wide = ("/Applications" if os.access("/Applications", os.W_OK)
                       else os.path.join(bare_home, "Applications"))
        check("installer: left to itself it goes for the copy in ~/Applications, else /Applications",
              with_err.endswith("install: the download does not match its SHA-256; %s is as it was\n" % home_copy)
              and bare_err.endswith("install: the download does not match its SHA-256; %s is as it was\n"
                                    % os.path.join(system_wide, app_name))
              and _folder_snapshot(work) == before and os.listdir(bare_home) == [],
              (with_err, bare_err))

        # The swap is two moves (the script's second and third). The last one failing, or
        # an interrupt once the old copy is out of the way, puts that copy back.
        def clumsily(**how):
            if os.path.exists(counted):
                os.unlink(counted)
            return says(install(good, into, ahead=clumsy, extra=how))

        failed = clumsily(MV_FAILS="3")
        failed_left = _folder_snapshot(work) == before
        interrupted = clumsily(MV_INTERRUPTS="2")
        interrupted_left = _folder_snapshot(work) == before
        check("installer: stopped between the two moves of the swap, it puts the old copy back",
              failed[0] == 1 and failed[1] == ""
              and failed[2].endswith("install: could not put the app in place; %s is as it was\n" % installed)
              and failed_left and interrupted[0] == 1 and interrupted[1] == "" and interrupted_left,
              (failed, failed_left, interrupted, interrupted_left))

        # Putting it back fails too: the old copy is kept where it is and named.
        stranded = clumsily(MV_FAILS="3 4")
        named = stranded[2].rstrip("\n").split("\n")[-1]
        kept = named[len("install: the copy that was installed is now "):]
        kept_whole = (named.startswith("install: the copy that was installed is now " + into + "/.cua-install.")
                      and _folder_snapshot(kept) == _folder_snapshot(pinned_app))
        if kept_whole:
            os.rename(kept, installed)
            shutil.rmtree(os.path.dirname(kept))
        check("installer: when it cannot even put it back, the old copy is kept and its place is told",
              stranded[0] == 1 and stranded[1] == "" and kept_whole and _folder_snapshot(work) == before,
              stranded)

        # A running app shows up in ps by the path it was started from. A link, because
        # a copy of a system binary is killed as it starts.
        console = os.path.join(installed, "Contents", "MacOS", "CUAConsole")
        if os.path.lexists(console):
            os.unlink(console)
        os.makedirs(os.path.dirname(console), exist_ok=True)
        os.symlink("/bin/sleep", console)
        by_link = os.path.join(work, "a link")
        os.symlink(into, by_link)
        before = _folder_snapshot(work)
        stand_ins.append(subprocess.Popen([console, "60"], stdin=subprocess.DEVNULL,
                                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        seen = listed("comm", console)
        told = [says(install(good, spelt))
                for spelt in (into, into + "/", os.path.join(work, ".", "Apps 'here'") + "//", by_link,
                              "Apps 'here'")]
        check("installer: it does not replace an app that is running, however the folder is spelt",
              seen and all(t == (1, "", "install: quit CUA Console first; %s is as it was\n" % installed)
                           for t in told)
              and _folder_snapshot(work) == before, (seen, told))
        end(stand_ins.pop())

        # An HTTP listener of the copy that was there: its command line begins with the
        # engine's path and --http.
        engine = os.path.join(installed, "Contents", "MacOS", "cua")
        stand_ins.append(subprocess.Popen([engine + " --http", "-c", "read line; :"], executable="/bin/sh",
                                          stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                          stderr=subprocess.DEVNULL))
        heard = listed("command", engine + " --http")
        r = install(good, into)
        check("installer: it says so when an HTTP listener is still the engine it replaced",
              heard and says(r) == (0, "installed %s (v9.8.7)\n"
                                       "HTTP access is still served by the engine that was replaced. To restart it:\n"
                                       "  \"%s\" --install-http\n" % (installed, engine), "")
              and runs(installed) == "latest", (heard, says(r)))
        end(stand_ins.pop())

        # Cut short on the way down the pipe, it must not run half of itself. The third
        # cut has every step up to the report in it; the last ends inside the call.
        fresh = os.path.join(work, "cut short")
        lines = source.splitlines(True)
        cuts = [b"".join(lines[:-1]), source[:len(source) // 2]]
        cuts += [source[:source.index(mark) + more]
                 for mark, more in ((b"main() {", 400), (b'    version="$(', 0)) if mark in source]
        cuts.append(b"".join(lines[:-1]) + b"{ main")
        results = [says(install(good, fresh, piped=cut)) for cut in cuts]
        check("installer: a script cut short installs nothing",
              len(cuts) == 5 and lines[-1].startswith(b'{ main "$@"; }') and not os.path.exists(fresh)
              and all(out == "" for _, out, _ in results) and os.listdir(scratch) == [], results)
    finally:
        for stand_in in stand_ins:
            stand_in.kill()
        shutil.rmtree(work, ignore_errors=True)
        shutil.rmtree(aside, ignore_errors=True)


def check_host_guard(cua):
    """Host-chain and known-host hard refusal via --debug-dump (offline)."""
    print("== host guard (offline)")
    work = tempfile.mkdtemp(prefix="cua-host-guard-")
    try:
        absent_state = os.path.join(work, "uncreated-state")
        env = {
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "HOME": os.path.join(work, "home"),
            "CUA_MCP_STATE_DIR": absent_state,
            "CUA_MCP_POLICY": os.path.join(absent_state, "policy.json"),
        }
        os.makedirs(env["HOME"])

        def dump(name, payload):
            raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
            done = subprocess.run([cua, "--debug-dump", name], input=raw,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  env=env, timeout=30)
            parsed = None
            if done.returncode == 0:
                try:
                    parsed = json.loads(done.stdout.decode("utf-8"))
                except ValueError:
                    parsed = None
            return done.returncode, parsed, done.stderr

        # 1. Exact iTerm chain with nil path on login and unbundled iTermServer; target allowed vs hosting.
        iterm_procs = [
            {"pid": 500, "parent": 400, "path": "/bin/zsh"},
            {"pid": 400, "parent": 300, "path": "/usr/local/bin/claude"},
            {"pid": 300, "parent": 200, "path": None},
            {"pid": 200, "parent": 100, "path": "/Users/u/Library/Application Support/iTerm2/iTermServer-1"},
            {"pid": 100, "parent": 1, "path": "/Applications/iTerm.app/Contents/MacOS/iTerm2"},
        ]
        ids = {"/Applications/iTerm.app": "com.googlecode.iterm2"}
        c_only, j_only, _ = dump("host-decide", {"start": 500, "processes": iterm_procs, "identifiers": ids})
        c_ok, j_ok, _ = dump("host-decide", {
            "start": 500, "processes": iterm_procs, "identifiers": ids,
            "target": {"bundleID": "com.example.app", "displayName": "Example",
                       "appPath": "/Applications/Example.app"},
            "app": "Example",
        })
        c_host, j_host, _ = dump("host-decide", {
            "start": 500, "processes": iterm_procs, "identifiers": ids,
            "target": {"bundleID": "COM.GOOGLECODE.ITERM2", "displayName": "iTerm2",
                       "appPath": "/Applications/iTerm.app"},
            "app": "iTerm2",
        })
        want_hosts = [{"path": "/Applications/iTerm.app", "bundleID": "com.googlecode.iterm2", "name": "iTerm"}]
        check("host-decide walks the chain purely from stdin and distinguishes allowed from hosting",
              c_only == 0 and j_only == {"hosts": want_hosts}
              and c_ok == 0 and j_ok == {"hosts": want_hosts, "refused": None}
              and c_host == 0 and j_host == {
                  "hosts": want_hosts,
                  "refused": {
                      "name": "iTerm",
                      "hosting": True,
                      "message": ("iTerm2 hosts the agent that is asking, so Computer Use never drives it. "
                                  "No policy or approval changes that."),
                  },
              }
              and not os.path.exists(absent_state),
              (j_only, j_ok, j_host))

        # 2. Symlinked bundle path and known table without any chain.
        real_app = os.path.join(work, "RealIDE.app")
        link_app = os.path.join(work, "LinkIDE.app")
        os.makedirs(real_app)
        os.symlink(real_app, link_app)
        c_sym, j_sym, _ = dump("host-decide", {
            "start": 10,
            "processes": [{"pid": 10, "parent": 1, "path": real_app + "/Contents/MacOS/ide"}],
            "identifiers": {},
            "target": {"bundleID": "", "displayName": "LinkIDE", "appPath": link_app + "/"},
            "app": "LinkIDE",
        })
        c_known, j_known, _ = dump("host-decide", {
            "start": 10,
            "processes": [{"pid": 10, "parent": 1, "path": "/usr/bin/python3"}],
            "identifiers": {},
            "target": {"bundleID": "com.mitchellh.ghostty", "displayName": "Ghostty",
                       "appPath": "/Applications/Ghostty.app"},
            "app": "Ghostty",
        })
        check("host-decide catches symlinked host paths (empty bundleID) and known agent apps",
              c_sym == 0 and (j_sym or {}).get("refused") == {
                  "name": "RealIDE",
                  "hosting": True,
                  "message": ("LinkIDE hosts the agent that is asking, so Computer Use never drives it. "
                              "No policy or approval changes that."),
              }
              and c_known == 0 and (j_known or {}).get("refused") == {
                  "name": "Ghostty",
                  "hosting": False,
                  "message": ("Ghostty is an app agents run in, so Computer Use never drives it. "
                              "No policy or approval changes that."),
              },
              (j_sym, j_known))

        # 3. A chain that cannot be followed to its root is unknown, and then nothing is driven.
        c_gap, j_gap, _ = dump("host-decide", {
            "start": 500, "processes": iterm_procs[:2], "identifiers": ids,
            "target": {"bundleID": "com.apple.TextEdit", "displayName": "TextEdit",
                       "appPath": "/System/Applications/TextEdit.app"},
            "app": "TextEdit",
        })
        deep = [{"pid": 1000 + i, "parent": 999 + i if i else 1,
                 "path": "/bin/sh" if i else "/Applications/Deep.app/Contents/MacOS/Deep"} for i in range(200)]
        c_deep, j_deep, _ = dump("host-decide", {"start": 1199, "processes": deep, "identifiers": {}})
        check("host-decide: a chain with a gap is unknown and refuses every app; a long one is followed to its end",
              c_gap == 0 and j_gap == {
                  "hosts": None,
                  "refused": {"name": None, "hosting": None,
                              "message": ("Computer Use could not find out which app this call was made from, "
                                          "so it drives nothing. No policy or approval changes that.")},
              }
              and c_deep == 0 and j_deep == {"hosts": [{"path": "/Applications/Deep.app", "bundleID": "", "name": "Deep"}]},
              (j_gap, j_deep))

        # 4. Malformed inputs exit 2, and authorize dump refuses known apps even in open mode.
        bad_codes = [dump("host-decide", bad)[0] for bad in (
            b"", b"not-json", b"[]", {}, {"start": "1", "processes": []},
            {"start": 1, "processes": "bad"}, {"start": 1, "processes": [], "target": 5},
        )]
        c_auth, j_auth, _ = dump("authorize", {
            "policy": {"mode": "open", "allow": ["com.anthropic.claudefordesktop", "Claude"],
                       "deny": ["Claude"]},
            "target": {"bundle_id": "com.anthropic.claudefordesktop", "display_name": "Claude",
                       "app_path": "/Applications/Claude.app"},
            "app": "Claude",
        })
        check("host-decide exits 2 on malformed input and authorize refuses known apps ahead of policy lists",
              bad_codes == [2] * len(bad_codes)
              and c_auth == 0
              and j_auth == {"denied": ("Claude is an app agents run in, so Computer Use never drives it. "
                                        "No policy or approval changes that.")}
              and not os.path.exists(absent_state),
              (bad_codes, j_auth))
    finally:
        shutil.rmtree(work, ignore_errors=True)


def check_http_transport(cua):
    """Run tests/http_transport.py as a subprocess and count its checks in."""
    print("== MCP over HTTP (tests/http_transport.py)")
    proc = subprocess.run([sys.executable, "-B", os.path.join(HERE, "http_transport.py"), cua],
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          timeout=300)
    out = proc.stdout.decode("utf-8", "replace")
    ansi = re.compile(r"\x1b\[[0-9;]*m")
    seen = 0
    saw_fail = False
    for line in out.splitlines():
        plain = ansi.sub("", line)
        if plain.startswith("  [PASS] "):
            seen += 1
            print(line)
        elif plain.startswith("  [FAIL] "):
            seen += 1
            saw_fail = True
            print(line)
            label = plain[len("  [FAIL] "):].split("  <- ", 1)[0]
            failures.append(label)
        elif plain.startswith("== "):
            print("  " + plain)
    if proc.returncode != 0 and not saw_fail:
        check("http_transport.py exited 0", False,
              (proc.stderr.decode("utf-8", "replace") or out)[-300:])
    elif seen == 0:
        check("http_transport.py ran checks", False,
              (proc.stderr.decode("utf-8", "replace") or out)[-300:])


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


# -- recorded references for native checks -----------------------------------
#
# Every run-specific value substituted into or out of tests/reference/*.json is
# defined once here. String placeholders are substituted longest-value-first on
# whole strings inside the JSON structure, including the text of UTF-8 bytes.
# Untidy suffixes (such as `//state/`) stay outside the placeholder so both
# engines are still held to the exact spelling.
# The zone the reference answers were recorded in. A date that names no zone is local
# time to both engines, so the answer depends on where it is asked: every engine started
# from here is told it is there. (On GitHub's runners, in UTC, such dates came out eight
# hours off.)
REFERENCE_ZONE = "Asia/Shanghai"

PLACEHOLDER_SPECS = (
    # Canonical (realpath) path of the scratch folder a check makes.
    ("{{WORK_REAL}}", "canonical scratch folder"),
    # Exact path of the scratch folder as given by tempfile.mkdtemp.
    ("{{WORK}}", "scratch folder"),
    # Canonical (realpath) system temporary directory.
    ("{{TMPDIR_REAL}}", "canonical system temp directory"),
    # System temporary directory as returned by tempfile.gettempdir().
    ("{{TMPDIR}}", "system temp directory"),
    # Canonical (realpath) HOME directory for the run.
    ("{{HOME_REAL}}", "canonical home directory"),
    # HOME directory seen by the engine.
    ("{{HOME}}", "home directory"),
    # Canonical (realpath) current working directory (for abspath/realpath of relative paths).
    ("{{CWD_REAL}}", "canonical working directory"),
    # Exact current working directory.
    ("{{CWD}}", "working directory"),
    # Canonical (realpath) parent of the current working directory (for `..`).
    ("{{CWD_PARENT_REAL}}", "canonical parent of working directory"),
    # Exact parent of the current working directory.
    ("{{CWD_PARENT}}", "parent of working directory"),
    # Canonical (realpath) repository root.
    ("{{ROOT_REAL}}", "canonical repository root"),
    # Exact repository root.
    ("{{ROOT}}", "repository root"),
    # Path of the Swift `cua` binary under test.
    ("{{NATIVE}}", "native binary path"),
    # Path of the Python interpreter running smoke.py.
    ("{{PYTHON}}", "python interpreter path"),
    # Launchd per-user domain prefix (`gui/<uid>`), used by `--remove-agent`.
    ("gui/{{UID}}", "launchd user domain prefix"),
    # Ephemeral loopback server address (`http://127.0.0.1:<port>`) started by download checks.
    ("http://127.0.0.1:{{PORT}}", "loopback HTTP server origin"),
    # Future and expired approval timestamps (`now + 3600`, `now - 3600`) inside file text.
    ("{{NOW_PLUS_3600}}", "future approval epoch string"),
    ("{{NOW_MINUS_3600}}", "expired approval epoch string"),
    # This machine's node name, which the stand-in reports to the service (exact string).
    ("{{NODE}}", "node name of the machine (exact string)"),
    # Exact whole-string process ids in lsof output (never matched as arbitrary substrings).
    ("{{PID}}", "test process id (exact string)"),
    ("{{CHILD_PID}}", "helper child process id (exact string)"),
    # Typed placeholders (stored as {"$placeholder": NAME}) for values whose JSON type is
    # int, bool, bytes, list, or str|None:
    #   NOW_PLUS_3600_INT, NOW_MINUS_3600_INT  — clock integers in approvals JSON
    #   SELF_APP, CHILD_APP, BROWSER_APPS      — parent app bundle names of test processes
    #   HOST_CODEX_APP, HOST_CODEX_RUNNING, HOST_AGENT_LOADED,
    #   HOST_APPROVAL_DIALOG, HOST_COPY_SOURCE — live host state read by --manage status/vendor
    #   HOST_ARCH, HOST_MACHINE                — host CPU architecture / platform.machine()
    #   ARCHIVE_BYTES, ARCHIVE_BYTES_PLUS_MORE — bytes of the generated test zip archive
)


class _PlaceholderTag(object):
    """Explicitly tags a value to deflate to {"$placeholder": name}."""

    def __init__(self, name):
        self.name = name


class _Placeholders(object):
    """Deflates run-specific values into placeholders and inflates them back."""

    def __init__(self, strings=(), inflate_strings=None, exact=None, values=None,
                 int_values=None, bytes_values=None):
        self.strings = [(token, val) for token, val in strings if val]
        self.inflate_strings = [(token, val) for token, val in (
            inflate_strings if inflate_strings is not None else self.strings) if val]
        self.exact = dict(exact or {})
        self.values = dict(values or {})
        self.int_values = dict(int_values or {})
        self.bytes_values = dict(bytes_values or {})
        # Longest value first; ties follow PLACEHOLDER_SPECS order (so CWD beats ROOT when equal).
        order = {token: idx for idx, (token, _) in enumerate(PLACEHOLDER_SPECS)}
        self._deflate_strings = sorted(
            self.strings, key=lambda pair: (-len(pair[1]), order.get(pair[0], 999)))
        self._inflate_strings = sorted(
            self.inflate_strings, key=lambda pair: (-len(pair[0]), order.get(pair[0], 999)))
        self._exact_to_token = {val: token for token, val in self.exact.items() if val}
        self._int_to_name = {val: name for name, val in self.int_values.items()}
        self._bytes_to_name = {val: name for name, val in self.bytes_values.items()}
        for name, val in self.int_values.items():
            self.values[name] = val
        for name, val in self.bytes_values.items():
            self.values[name] = val

    def extend(self, strings=(), exact=None, values=None, int_values=None, bytes_values=None):
        def merge(base):
            out = list(base)
            existing = {token: idx for idx, (token, _) in enumerate(out)}
            for token, val in strings:
                if token in existing:
                    out[existing[token]] = (token, val)
                else:
                    out.append((token, val))
            return out

        return _Placeholders(
            strings=merge(self.strings),
            inflate_strings=merge(self.inflate_strings),
            exact=dict(self.exact, **(exact or {})),
            values=dict(self.values, **(values or {})),
            int_values=dict(self.int_values, **(int_values or {})),
            bytes_values=dict(self.bytes_values, **(bytes_values or {})),
        )

    def deflate_str(self, text):
        if text in self._exact_to_token:
            return self._exact_to_token[text]
        out = text
        for token, val in self._deflate_strings:
            if val in out:
                out = out.replace(val, token)
        return out

    def inflate_str(self, text):
        if text in self.exact:
            return self.exact[text]
        out = text
        for token, val in self._inflate_strings:
            if token in out:
                out = out.replace(token, val)
        return out

    def deflate(self, value):
        if isinstance(value, _PlaceholderTag):
            return {"$placeholder": value.name}
        if type(value) is int and value in self._int_to_name:
            return {"$placeholder": self._int_to_name[value]}
        if isinstance(value, bytes):
            if value in self._bytes_to_name:
                return {"$placeholder": self._bytes_to_name[value]}
            try:
                text = value.decode("utf-8")
                if text.encode("utf-8") == value:
                    return {"$type": "bytes_utf8", "text": self.deflate_str(text)}
            except UnicodeDecodeError:
                pass
            return {"$type": "bytes", "base64": base64.b64encode(value).decode("ascii")}
        if isinstance(value, str):
            return self.deflate_str(value)
        if isinstance(value, tuple):
            return {"$type": "tuple", "items": [self.deflate(item) for item in value]}
        if isinstance(value, set):
            items = [self.deflate(item) for item in value]
            items.sort(key=lambda item: json.dumps(item, sort_keys=True, ensure_ascii=False))
            return {"$type": "set", "items": items}
        if isinstance(value, list):
            return [self.deflate(item) for item in value]
        if isinstance(value, dict):
            if all(isinstance(k, str) for k in value) and "$type" not in value and "$placeholder" not in value:
                return {self.deflate_str(k): self.deflate(v) for k, v in value.items()}
            pairs = [[self.deflate(k), self.deflate(v)] for k, v in value.items()]
            pairs.sort(key=lambda kv: json.dumps(kv[0], sort_keys=True, ensure_ascii=False))
            return {"$type": "dict", "items": pairs}
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            return {"$type": "float", "value": repr(value)}
        if isinstance(value, BaseException):
            return {"$type": "exception", "class": type(value).__name__,
                    "message": self.deflate_str(str(value))}
        return value

    def inflate(self, value):
        if isinstance(value, str):
            return self.inflate_str(value)
        if isinstance(value, list):
            return [self.inflate(item) for item in value]
        if isinstance(value, dict):
            if "$placeholder" in value and len(value) == 1:
                return self.values[value["$placeholder"]]
            if "$type" in value:
                kind = value["$type"]
                if kind == "bytes_utf8":
                    return self.inflate_str(value["text"]).encode("utf-8")
                if kind == "bytes":
                    return base64.b64decode(value["base64"])
                if kind == "tuple":
                    return tuple(self.inflate(item) for item in value["items"])
                if kind == "set":
                    return set(self.inflate(item) for item in value["items"])
                if kind == "dict":
                    return {self.inflate(k): self.inflate(v) for k, v in value["items"]}
                if kind == "float":
                    return float(value["value"])
                if kind == "exception":
                    return {"$exception": value["class"], "message": self.inflate_str(value["message"])}
            return {self.inflate_str(k): self.inflate(v) for k, v in value.items()}
        return value


def _base_placeholders(work, native, home=None):
    """Build the run's placeholder map from the single central definition."""
    home = home if home is not None else os.path.expanduser("~")
    tmpdir = tempfile.gettempdir()
    cwd = os.getcwd()
    cwd_parent = os.path.dirname(cwd)
    strings = [
        ("{{WORK_REAL}}", os.path.realpath(work)),
        ("{{WORK}}", work),
        ("{{TMPDIR_REAL}}", os.path.realpath(tmpdir)),
        ("{{TMPDIR}}", tmpdir),
        ("{{HOME_REAL}}", os.path.realpath(home)),
        ("{{HOME}}", home),
        ("{{CWD_REAL}}", os.path.realpath(cwd)),
        ("{{CWD}}", cwd),
        ("{{CWD_PARENT_REAL}}", os.path.realpath(cwd_parent)),
        ("{{CWD_PARENT}}", cwd_parent),
        ("{{ROOT_REAL}}", os.path.realpath(ROOT)),
        ("{{ROOT}}", ROOT),
        ("{{NATIVE}}", native),
        ("{{PYTHON}}", sys.executable),
    ]
    # Keep distinct-realpath entries only when realpath actually differs, so deflation
    # chooses {{WORK}} / {{HOME}} / {{CWD}} rather than *_REAL when paths are canonical.
    pairs = []
    seen_values = set()
    for token, val in strings:
        if token.endswith("_REAL}}"):
            plain_token = token.replace("_REAL}}", "}}")
            plain_val = dict(strings).get(plain_token)
            if val == plain_val:
                continue
        if val not in seen_values:
            pairs.append((token, val))
            seen_values.add(val)
    # Inflation still needs *_REAL tokens mapped even when realpath == path on this run.
    ph = _Placeholders(strings=pairs, inflate_strings=strings, exact={"{{NODE}}": os.uname().nodename})
    ph.values["HOST_MACHINE"] = platform.machine()
    ph.values["HOST_ARCH"] = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x64"
    return ph


class _RefSection(object):
    """One file under tests/reference/<name>.json."""

    def __init__(self, book, name):
        self.book = book
        self.name = name
        self.filename = name + ".json"
        self.path = os.path.join(book.directory, self.filename)
        self.mode = book.mode
        self.dirty = False
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            self.data = loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError):
            self.data = {}

    def load(self, key, ph):
        if key not in self.data:
            return False, None
        return True, ph.inflate(self.data[key])

    def bless(self, key, value, ph):
        self.data[key] = ph.deflate(value)
        self.dirty = True

    def save(self):
        if self.mode == "bless" and self.dirty:
            os.makedirs(self.book.directory, exist_ok=True)
            with open(self.path, "w", encoding="utf-8") as fh:
                json.dump(self.data, fh, ensure_ascii=False, indent=1, sort_keys=True)
                fh.write("\n")

    def compare(self, key, label, swift_val, ph, extra_ok=True, detail=None,
                bless_val=None):
        """Compare `swift_val` against tests/reference (replay/bless).

        Returns `(found, ours)` where `ours` is the expected recorded value (or `None` when
        missing in replay). In bless mode, `swift_val` (or `bless_val` when given) replaces
        the recorded entry only when `extra_ok` holds.
        """
        found, ours = self.load(key, ph)
        if not found:
            if self.mode == "bless" and extra_ok:
                self.bless(key, swift_val if bless_val is None else bless_val, ph)
                check_blessed(label, key)
                return True, swift_val
            check(label, False, "missing reference key %r in %s" % (key, self.filename))
            return False, None
        if swift_val == ours and extra_ok:
            check(label, True)
            return True, ours
        if self.mode == "bless" and extra_ok:
            target = swift_val if bless_val is None else bless_val
            self.bless(key, target, ph)
            check_blessed(label, key)
            return True, target
        msg = detail(ours, swift_val) if callable(detail) else (detail if detail is not None else (ours, swift_val))
        check(label, False, msg)
        return True, ours


class _RefBook(object):
    def __init__(self, mode, directory=REFERENCE_DIR):
        self.mode = mode
        self.directory = directory
        self._sections = {}

    def section(self, name):
        if name not in self._sections:
            self._sections[name] = _RefSection(self, name)
        return self._sections[name]

    def save_all(self):
        for sec in self._sections.values():
            sec.save()


def _parent_app(pid):
    """The name of the app bundle that started process `pid`, or None (stdlib only)."""
    try:
        libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
        info = ctypes.create_string_buffer(136)
        if libproc.proc_pidinfo(int(pid), 3, ctypes.c_uint64(0), info, 136) != 136:
            return None
        parent = struct.unpack_from("<I", info.raw, 16)[0]
        path = ctypes.create_string_buffer(4096)
        if libproc.proc_pidpath(parent, path, 4096) <= 0:
            return None
    except Exception:
        return None
    for part in path.value.decode("utf-8", "replace").split("/"):
        if part.endswith(".app"):
            return part[:-4]
    return None


def _bundle_info(app_path):
    try:
        with open(os.path.join(app_path, "Contents", "Info.plist"), "rb") as fh:
            info = plistlib.load(fh)
        return info if isinstance(info, dict) else {}
    except Exception:
        return {}


def _tree_complete(tree):
    service = os.path.join(tree, "Codex Computer Use.app")
    return (os.path.isdir(service)
            and os.path.isfile(os.path.join(service, "Contents", "MacOS", "SkyComputerUseService"))
            and os.path.isfile(os.path.join(tree, "bin", "node_repl"))
            and os.path.isfile(os.path.join(tree, "bin", "node")))


def _entry_of(cua):
    """What the engine calls itself (`Config.entry`): its executable with symlinks resolved the
    way Foundation resolves them, which drops a leading /private when what is left exists."""
    real = os.path.realpath(cua)
    if real.startswith("/private/") and os.path.exists(real[len("/private"):]):
        return real[len("/private"):]
    return real


def _wrapper_runs(wrapper, cua):
    """True when `<state>/bin/codex` hands its arguments to this `cua`. The engine quotes its
    own path for the shell where it has to: the space in `CUA Console.app`."""
    lines = wrapper.split("\n")
    if not wrapper.startswith("#!/bin/bash\n") or len(lines) < 3 or lines[-1] != "":
        return False
    try:
        words = shlex.split(lines[-2])
    except ValueError:
        return False
    return (len(words) == 3 and words[0] == "exec" and lines[-2].endswith(' "$@"')
            and os.path.basename(words[1]) == "cua"
            and os.path.realpath(words[1]) == os.path.realpath(cua))


def _host_status_values(env, cua=None):
    """Live machine-state values read by `--manage status` and `--manage vendor`,
    computed directly via stdlib so replay works on any Mac or CI runner."""
    import glob
    home = env.get("HOME") or os.path.expanduser("~")
    candidates = []
    override = env.get("CODEX_APP_PATH")
    if override and override.strip():
        candidates.append(override.strip())
    candidates += ["/Applications/ChatGPT.app", "/Applications/Codex.app",
                   os.path.join(home, "Applications", "ChatGPT.app")]
    candidates += sorted(glob.glob("/Applications/*.app"))
    codex_app = None
    for path in candidates:
        if _bundle_info(path).get("CFBundleIdentifier") == "com.openai.codex":
            codex_app = path
            break
    codex_running = False
    try:
        names = subprocess.run(["launchctl", "print", "gui/%d" % os.getuid()],
                               capture_output=True, text=True,
                               stdin=subprocess.DEVNULL, timeout=20).stdout
    except Exception:
        names = ""
    if "application.com.openai.codex." in names or "\tcom.openai.codex" in names:
        codex_running = True
    elif codex_app:
        needle = os.path.join(codex_app, "Contents", "MacOS")
        try:
            procs = subprocess.run(
                ["ps", "-A", "-o", "command="],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, timeout=10).stdout.decode("utf-8", "replace")
            codex_running = any(needle in line and not line.lstrip().startswith(("pgrep ", "/usr/bin/pgrep "))
                                for line in procs.splitlines())
        except Exception:
            codex_running = False
    try:
        agent_loaded = subprocess.run(
            ["launchctl", "print", "gui/%d/%s" % (os.getuid(), AGENT_LABEL)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=15).returncode == 0
    except Exception:
        agent_loaded = False
    # As Dialog.consoleBundles has it: the app the engine sits in comes first.
    bundles, inside = [], _entry_of(cua) if cua else ""
    while len(inside) > 1:
        if inside.endswith(".app"):
            bundles.append(inside)
            break
        inside = os.path.dirname(inside)
    for folder in (os.path.join(home, "Applications"), "/Applications"):
        if os.path.join(folder, "CUA Console.app") not in bundles:
            bundles.append(os.path.join(folder, "CUA Console.app"))
    dialog_helper = "osascript"
    for bundle in bundles:
        info = _bundle_info(bundle)
        if info.get("CFBundleIdentifier") == CONSOLE and info.get("CUAApprovalPrompt") == 1:
            binary = os.path.join(bundle, "Contents", "MacOS", str(info.get("CFBundleExecutable") or ""))
            if os.path.isfile(binary) and os.access(binary, os.X_OK):
                dialog_helper = binary
                break
    cua_rel = os.path.join("Contents", "Resources", "cua_node")
    svc_rel = os.path.join(cua_rel, "lib", "node_modules", "@oai", "sky", "Codex Computer Use.app")
    has_svc = any(os.path.exists(os.path.join(app, svc_rel)) for app in candidates)
    has_repl = any(os.path.exists(os.path.join(app, cua_rel, "bin", "node_repl")) for app in candidates)
    has_node = any(os.path.exists(os.path.join(app, cua_rel, "bin", "node")) for app in candidates)
    copy_source = "the installed Codex app" if (has_svc and has_repl and has_node) else None
    return {
        "HOST_CODEX_APP": codex_app or "(not found)",
        "HOST_CODEX_RUNNING": codex_running,
        "HOST_AGENT_LOADED": agent_loaded,
        "HOST_APPROVAL_DIALOG": dialog_helper,
        "HOST_COPY_SOURCE": copy_source,
    }


# Self-contained daemon unix-socket helpers for replay (zero engine imports).
_DAEMON_SETTINGS_PREFIXES = ("CUA_", "CODEX_", "SKY_CUA_", "NODE_REPL_")


# What only says how long a resident process stays, or where one listens: not part of
# what a call depends on (Daemon.settingsExcluded).
_DAEMON_SETTINGS_EXCLUDED = ("CUA_DAEMON_IDLE", "CUA_HTTP_IDLE", "CUA_HTTP_PORT")


def _daemon_settings_digest(env):
    relevant = sorted((k, v) for k, v in env.items()
                      if k.startswith(_DAEMON_SETTINGS_PREFIXES) and k not in _DAEMON_SETTINGS_EXCLUDED)
    return hashlib.sha256(json.dumps(relevant).encode("utf-8")).hexdigest()


def _daemon_ask(sock_path, message, timeout=5.0):
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        conn.settimeout(timeout)
        conn.connect(sock_path)
        conn.sendall(json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n")
        line = conn.makefile("rb").readline(64 * 1024 * 1024 + 1)
        if not line.endswith(b"\n"):
            return None
        reply = json.loads(line.decode("utf-8"))
        return reply if isinstance(reply, dict) else None
    except (OSError, ValueError):
        return None
    finally:
        conn.close()


def _daemon_ping(sock_path):
    reply = _daemon_ask(sock_path, {"ping": True})
    return reply if reply and "pid" in reply else None


def _daemon_wait_gone(sock_path, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _daemon_ping(sock_path) is None and not os.path.exists(sock_path):
            return True
        time.sleep(0.05)
    return _daemon_ping(sock_path) is None


def _daemon_stop(sock_path):
    if _daemon_ask(sock_path, {"stop": True}):
        _daemon_wait_gone(sock_path)
        return True
    return False


class _ForeignDaemon(object):
    """Minimal peer daemon speaking the daemon socket protocol for stale-build replay."""

    def __init__(self, sock_path, build_id="foreign-replay-build", pid=None):
        self.sock_path = sock_path
        self.build_id = build_id
        self.pid = pid if pid is not None else os.getpid()
        self._stop = threading.Event()
        self._sock = None
        self._inode = None
        self._thread = None

    def start(self):
        if os.path.lexists(self.sock_path):
            os.unlink(self.sock_path)
        os.makedirs(os.path.dirname(self.sock_path), exist_ok=True)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(self.sock_path)
        os.chmod(self.sock_path, 0o600)
        self._inode = os.lstat(self.sock_path).st_ino
        sock.listen(4)
        sock.settimeout(0.2)
        self._sock = sock
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        try:
            while not self._stop.is_set():
                try:
                    conn, _ = self._sock.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                with conn:
                    conn.settimeout(2.0)
                    raw = conn.makefile("rb").readline(64 * 1024 * 1024 + 1)
                    try:
                        msg = json.loads(raw.decode("utf-8")) if raw else None
                    except ValueError:
                        msg = None
                    if not isinstance(msg, dict):
                        continue
                    if msg.get("ping"):
                        conn.sendall((json.dumps({"pid": self.pid, "idle": 30}) + "\n").encode("utf-8"))
                    elif msg.get("stop"):
                        conn.sendall((json.dumps({"ok": True}) + "\n").encode("utf-8"))
                        self._stop.set()
                    elif msg.get("build") != self.build_id:
                        conn.sendall((json.dumps({"refused": "stale"}) + "\n").encode("utf-8"))
                        self._stop.set()
        finally:
            self._cleanup()

    def _cleanup(self):
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._inode is not None:
            try:
                if os.lstat(self.sock_path).st_ino == self._inode:
                    os.unlink(self.sock_path)
            except OSError:
                pass
            self._inode = None

    def close(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
        self._cleanup()


# Pure-Python Ed25519 curve arithmetic (RFC 8032), kept in tests so replay signs
# test archives without importing lib.vendor_fetch.
_ED25519_P = 2 ** 255 - 19
_ED25519_Q = 2 ** 252 + 27742317777372353535851937790883648493
_ED25519_D = (-121665 * pow(121666, _ED25519_P - 2, _ED25519_P)) % _ED25519_P
_ED25519_I = pow(2, (_ED25519_P - 1) // 4, _ED25519_P)


def _ed25519_xrecover(y):
    xx = (y * y - 1) * pow(_ED25519_D * y * y + 1, _ED25519_P - 2, _ED25519_P)
    x = pow(xx, (_ED25519_P + 3) // 8, _ED25519_P)
    if (x * x - xx) % _ED25519_P != 0:
        x = (x * _ED25519_I) % _ED25519_P
    if x % 2 != 0:
        x = _ED25519_P - x
    return x


def _ed25519_edwards(p1, p2):
    x1, y1 = p1
    x2, y2 = p2
    k = _ED25519_D * x1 * x2 * y1 * y2
    x3 = (x1 * y2 + x2 * y1) * pow(1 + k, _ED25519_P - 2, _ED25519_P)
    y3 = (y1 * y2 + x1 * x2) * pow(1 - k, _ED25519_P - 2, _ED25519_P)
    return (x3 % _ED25519_P, y3 % _ED25519_P)


def _ed25519_scalarmult(point, scalar):
    result = (0, 1)
    while scalar > 0:
        if scalar & 1:
            result = _ed25519_edwards(result, point)
        point = _ed25519_edwards(point, point)
        scalar >>= 1
    return result


def _ed25519_isoncurve(point):
    x, y = point
    return (-x * x + y * y - 1 - _ED25519_D * x * x * y * y) % _ED25519_P == 0


_ED25519_BY = (4 * pow(5, _ED25519_P - 2, _ED25519_P)) % _ED25519_P
_ED25519_B = (_ed25519_xrecover(_ED25519_BY) % _ED25519_P, _ED25519_BY)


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


def check_native(native, mode="replay"):
    """Replay the recorded reference checks against the built `cua` binary."""
    print("== the Swift engine agrees with this one (offline)")
    if not check("it is built", os.path.isfile(native) and os.access(native, os.X_OK), native):
        return
    book = _RefBook(mode)
    sec = book.section("check_native")
    work = tempfile.mkdtemp(prefix="cua-native-")
    names = ("CUA_MCP_STATE_DIR", "CUA_MCP_POLICY", "CODEX_HOME", "CUA_SHIM_DIR", "HOME")
    kept = {name: os.environ.get(name) for name in names}
    # Spelled the awkward way on purpose: the path must not be tidied unexpectedly.
    state = work + "//state/"
    policy_path = os.path.join(work, "policy.json")
    # A home of its own. The approval lock is kept under the user's home and every engine
    # on this Mac goes by it: with the real one, a question asked here stopped the user's
    # own sessions (and another run of this file) for as long as it took, and a dialog
    # of theirs failed these checks.
    os.environ.update(CUA_MCP_STATE_DIR=state, CUA_MCP_POLICY=policy_path,
                      CODEX_HOME=os.path.join(work, "codex"), HOME=os.path.join(work, "user"))
    os.environ.pop("CUA_SHIM_DIR", None)
    os.makedirs(os.environ["CODEX_HOME"])
    os.makedirs(os.environ["HOME"])
    ph = _base_placeholders(work, native)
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

    def dumped_strict(name, *sent, env=None):
        """`--debug-dump NAME` returning `(returncode, parsed, json_ok)` so parse failure
        is never confused with a legitimate JSON `null`."""
        said = run("--debug-dump", name, env=env,
                   sent=json.dumps(sent[0]).encode("utf-8") if sent else None)
        try:
            return said.returncode, json.loads(said.stdout.decode("utf-8")), True
        except ValueError:
            return said.returncode, None, False

    def dumped(name, *sent, env=None):
        """`--debug-dump NAME`, fed the JSON of `sent` when there is one (None included)."""
        code, parsed, _ = dumped_strict(name, *sent, env=env)
        return code, parsed

    try:
        tested = run("--selftest")
        check("its own checks pass", tested.returncode == 0 and b"FAIL" not in tested.stdout,
              [line for line in tested.stdout.decode("utf-8", "replace").split("\n")
               if line.startswith("FAIL")] or tested.stderr[-300:])

        code, said, ok = dumped_strict("constants")
        sec.compare(
            "version, protocol, labels, paths and instructions are the same",
            "version, protocol, labels, paths and instructions are the same",
            said, ph,
            extra_ok=(code == 0 and ok and isinstance(said, dict)),
            detail=lambda ours, got: {key: (ours[key], (got or {}).get(key)) for key in ours
                                      if (got or {}).get(key) != ours[key]})

        bridge_swift = _read(os.path.join(ROOT, "app", "Sources", "CUAEngine", "bridge.js"))
        sec.compare(
            "it carries this engine's bridge.js, byte for byte",
            "it carries this engine's bridge.js, byte for byte",
            bridge_swift, ph,
            extra_ok=(isinstance(bridge_swift, bytes) and len(bridge_swift) > 0),
            detail="")
        bridge_filled = run("--debug-dump", "bridge").stdout
        sec.compare(
            "and fills it in the same way",
            "and fills it in the same way",
            bridge_filled, ph,
            extra_ok=(isinstance(bridge_filled, bytes) and len(bridge_filled) > 0),
            detail="")

        theirs_plist = run("--debug-dump", "agent-plist").stdout
        wrapper = (_read(os.path.join(state, "bin", "codex")) or b"").decode("utf-8")
        wrapper_exec = os.access(os.path.join(state, "bin", "codex"), os.X_OK)
        sec.compare(
            "both write the same LaunchAgent, byte for byte",
            "both write the same LaunchAgent, byte for byte",
            theirs_plist, ph,
            extra_ok=(isinstance(theirs_plist, bytes) and len(theirs_plist) > 0),
            detail=lambda _ours, got: (got or b"").decode("utf-8", "replace"))
        check("the codex it puts on the service's PATH is itself",
              _wrapper_runs(wrapper, native) and wrapper_exec, wrapper)

        shown = [run("--debug-dump", "state-text", sent=sent.encode("utf-8"))
                 .stdout.decode("utf-8") for _, sent, _ in RENDERINGS]
        sec.compare(
            "an accessibility tree is rendered the same",
            "an accessibility tree is rendered the same",
            shown, ph,
            extra_ok=(shown == [expected for _, _, expected in RENDERINGS]),
            detail=lambda _ours, got: [label for (label, _, expected), val in zip(RENDERINGS, got)
                                       if val != expected])

        sw_policies, sw_pol_ok = [], True
        for stored in NATIVE_POLICIES:
            code, theirs, ok = dumped_strict("policy", stored)
            if code == 0:
                if not ok or not isinstance(theirs, dict):
                    sw_pol_ok = False
                sw_policies.append(theirs)
            else:
                sw_policies.append(None)
        sec.compare(
            "a policy file means the same to both, and both refuse the same ones",
            "a policy file means the same to both, and both refuse the same ones",
            sw_policies, ph,
            extra_ok=sw_pol_ok,
            detail=lambda ours, got: [(stored, a, b) for stored, a, b in zip(NATIVE_POLICIES, ours, got)
                                      if a != b][:2])

        sw_decisions, sw_dec_ok = [], True
        for stored, target, app in NATIVE_DECISIONS:
            code, theirs, ok = dumped_strict("authorize", {"policy": stored, "target": target, "app": app})
            if code != 0 or not ok or not isinstance(theirs, dict):
                sw_dec_ok = False
            sw_decisions.append(theirs)
        sec.compare(
            "an app is allowed or refused alike, in the same words",
            "an app is allowed or refused alike, in the same words",
            sw_decisions, ph,
            extra_ok=sw_dec_ok,
            detail=lambda ours, got: [(stored, app, a, b)
                                      for (stored, _, app), a, b in zip(NATIVE_DECISIONS, ours, got)
                                      if a != b][:2])

        ask = {"policy": {"mode": "ask"}, "target": TEXTEDIT, "app": "TextEdit"}
        code, said, ok = dumped_strict("authorize", ask)
        sec.compare(
            "with no dialog to show, asking is a no in the same words",
            "with no dialog to show, asking is a no in the same words",
            said, ph,
            extra_ok=(code == 0 and ok and isinstance(said, dict)
                      and "could not show an approval dialog" in said.get("denied", "")))
        approvals = os.path.join(state, "approvals.json")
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
              (said or {}).get("denied") == ("An approval dialog is waiting for the user; nothing runs until "
                                             "it is answered. Wait for the user instead of retrying."), said)

        sent = ("\n".join(json.dumps(message) for message in NATIVE_ASKED)
                + "\nnot json\n").encode("utf-8")
        trace_path = os.path.join(state, "appserver-shim.log")

        def _run_appserver(program):
            said_app = run(program=program + ["app-server", "--listen", "stdio://"], sent=sent)
            lines = [json.loads(line) for line in said_app.stdout.decode("utf-8").split("\n") if line]
            for line in lines:
                line.pop("emittedAtMs", None)
            return said_app.returncode, lines, said_app.stdout

        sw_code, sw_lines, sw_raw = _run_appserver([native])
        sec.compare(
            "the app-server stand-in answers the service the same",
            "the app-server stand-in answers the service the same",
            (sw_code, sw_lines), ph,
            extra_ok=(len(sw_lines) == 9),
            detail=lambda ours, got: [pair for pair in zip(ours[1], got[1]) if pair[0] != pair[1]][:2]
            or (len(ours[1]), len(got[1])))
        check("with no token, no account, and nothing out of auth.json",
              secret.encode("utf-8") not in sw_raw
              and any(line.get("result", {}).get("authToken", 0) is None for line in sw_lines)
              and any(line.get("result", {}).get("account", 0) is None for line in sw_lines))
        trace = (_read(trace_path) or b"").decode("utf-8")
        words = [line.split(" ")[1:] for line in trace.split("\n") if line]
        sw_methods = [entry[1] for entry in words] if all(len(entry) == 2 for entry in words) else words
        sec.compare(
            "its trace holds method names and nothing else",
            "its trace holds method names and nothing else",
            sw_methods, ph,
            extra_ok=(len(words) == 6 and all(len(entry) == 2 and entry[0].startswith("pid=")
                                              for entry in words)),
            detail=lambda _ours, _got: trace)

        refused = [run("--call", "get_app_state", "--json", "[1]"),
                   run("--call", "nope", "--json", "{}")]
        check("a call it cannot make sense of it refuses, and does nothing",
              [said.returncode for said in refused] == [2, 2]
              and b"--json must be a JSON object" in refused[0].stderr
              and b"unknown tool 'nope'" in refused[1].stderr,
              [(said.returncode, said.stderr[-120:]) for said in refused])

        check_native_catalogue(run, book, ph)
        check_native_dialog(dumped_strict, book, ph)
        check_native_policy_file(run, book, ph, policy_path)
        check_native_calls(native, work, book, ph, policy_path)
        check_native_browser(native, run, dumped_strict, work, book, ph, state, policy_path)
        check_native_stdio(run, book, ph)
        check_native_daemon(run, book, ph, state)
        check_native_manage(native, work, book, ph, state, policy_path)
        check_native_vendor(native, run, dumped, dumped_strict, work, book, ph)
        book.save_all()
    finally:
        for name, value in kept.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        shutil.rmtree(work, ignore_errors=True)


def check_native_catalogue(run, book, ph):
    """The tools an agent is offered: every one, word for word and in the same order."""
    sec = book.section("check_native_catalogue")
    try:
        listed = json.loads(run("--list-tools").stdout.decode("utf-8"))
    except ValueError:
        listed = {}
    theirs = listed.get("tools") or []
    theirs_server = listed.get("server")
    theirs_order = [tool.get("name") for tool in theirs if isinstance(tool, dict)]
    label = "it offers the same tools in the same words (%d of %d)" % (len(theirs), len(EXPECTED_TOOLS))
    invariant_ok = (theirs_order == EXPECTED_TOOLS and isinstance(theirs_server, dict))

    missing, differing, blessed = [], [], []
    theirs_by_name = {tool["name"]: tool for tool in theirs if isinstance(tool, dict) and "name" in tool}

    def check_part(key, got_val, allow_bless=True):
        found, want = sec.load(key, ph)
        if not found:
            if book.mode == "bless" and allow_bless and invariant_ok:
                sec.bless(key, got_val, ph)
                blessed.append(key)
            else:
                missing.append(key)
        elif want != got_val:
            if book.mode == "bless" and allow_bless and invariant_ok:
                sec.bless(key, got_val, ph)
                blessed.append(key)
            else:
                differing.append((key, want, got_val))

    check_part("server", theirs_server)
    check_part("tool_order", theirs_order)
    for name in EXPECTED_TOOLS:
        check_part("tool: %s" % name, theirs_by_name.get(name), allow_bless=(name in theirs_by_name))
    if missing:
        check(label, False, "missing reference key(s): " + ", ".join(missing[:3]))
    elif blessed and not differing and invariant_ok:
        check_blessed(label, blessed)
    else:
        check(label, not differing and invariant_ok, differing[:1] or (theirs_order, theirs_server))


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


def check_native_dialog(dumped_strict, book, ph):
    """The system dialog's title, buttons and text, in both languages."""
    sec = book.section("check_native_dialog")
    differing, missing, blessed = [], [], []
    for language in ("zh", "en"):
        for subject in NATIVE_SUBJECTS:
            subject_id = subject.get("id") or subject.get("host")
            for minutes in (1, 30, 60, 90, 1440):
                key = "%s / %s:%s / %dm" % (language, subject["kind"], subject_id, minutes)
                code, theirs, ok = dumped_strict("dialog-text", {
                    "subject": subject, "minutes": minutes, "language": language})
                valid_sw = (code == 0 and ok and isinstance(theirs, dict))
                found, ours = sec.load(key, ph)
                if not found:
                    if book.mode == "bless" and valid_sw:
                        sec.bless(key, theirs, ph)
                        blessed.append(key)
                    else:
                        missing.append(key)
                elif not valid_sw or ours != theirs:
                    if book.mode == "bless" and valid_sw:
                        sec.bless(key, theirs, ph)
                        blessed.append(key)
                    else:
                        differing.append((language, minutes, ours, theirs))
    label = "an approval dialog reads the same from both, in Chinese and in English"
    if missing:
        check(label, False, "missing reference key(s): " + ", ".join(missing[:3]))
    elif blessed and not differing:
        check_blessed(label, blessed)
    else:
        check(label, not differing, differing[:1])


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


def check_native_policy_file(run, book, ph, policy_path):
    """\"Always allow\" rewrites the user's policy file: replay against the recorded files."""
    sec = book.section("check_native_policy_file")
    differing, missing, blessed = [], [], []
    try:
        for idx, (text, name, entry, section) in enumerate(NATIVE_ADDITIONS):
            key = "%02d: %s %s (%s)" % (idx, section or "root", name, entry)
            said = run("--debug-dump", "policy-text", sent=json.dumps(
                {"text": text, "name": name, "entry": entry, "section": section}).encode("utf-8"))
            # Guard against crash/unknown error posing as a legitimate refusal (None).
            valid_sw = said.returncode == 0 or (said.returncode == 1 and said.stdout == b"")
            theirs = said.stdout.decode("utf-8") if said.returncode == 0 else None
            found, ours = sec.load(key, ph)
            if not found:
                if book.mode == "bless" and valid_sw:
                    sec.bless(key, theirs, ph)
                    blessed.append(key)
                else:
                    missing.append(key)
            elif not valid_sw or ours != theirs:
                if book.mode == "bless" and valid_sw:
                    sec.bless(key, theirs, ph)
                    blessed.append(key)
                else:
                    differing.append((text, entry, ours, theirs))
    finally:
        if os.path.exists(policy_path):
            os.remove(policy_path)
    label = "an entry added to the policy file leaves the same file, and both refuse the same ones"
    if missing:
        check(label, False, "missing reference key(s): " + ", ".join(missing[:3]))
    elif blessed and not differing:
        check_blessed(label, blessed)
    else:
        check(label, not differing, differing[:1])


def _native_scenarios():
    """(what is checked, policy, the service's replies, the calls, a plain keyboard?)"""
    app, policy_request = "TextEdit", "ComputerUseIPCAppPolicyRequest"
    request_types = {
        "GET_SKYSHOT": IPC_GET_SKYSHOT,
        "PERFORM_ACTION": IPC_PERFORM_ACTION,
        "FRONTMOST_WINDOW": IPC_FRONTMOST_WINDOW,
        "LIST_APPS": IPC_LIST_APPS,
    }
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
        policy_request: [decided("allowed")], IPC_GET_SKYSHOT: [state()],
        IPC_PERFORM_ACTION: [done],
        IPC_FRONTMOST_WINDOW: [{"ok": True, "result": {
            "bundleIdentifier": "com.apple.TextEdit", "name": "TextEdit",
            "windowTitle": "doc.txt", "extra": 1}}],
        IPC_LIST_APPS: [{"ok": True, "result": [
            {"bundleIdentifier": "com.apple.TextEdit", "displayName": "TextEdit",
             "isRunning": True, "useCount": 3}, {"displayName": "Nameless"}, {}]}],
    }

    def replies(**changed):
        return dict(base, **{request_types.get(name, name): held for name, held in changed.items()})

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


def check_native_calls(native, work, book, ph, policy_path):
    """Every app tool against a stand-in for the service: sent requests, answers and audit records."""
    sec = book.section("check_native_calls")

    def prepare(policy, name):
        path = os.path.join(work, "audit-%s.jsonl" % name)
        if os.path.exists(path):
            os.remove(path)
        with open(policy_path, "w", encoding="utf-8") as fh:
            json.dump(dict({"mode": "open", "screenshots": "text", "audit": {"path": path}},
                           **policy), fh)
        return path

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

    def diff_detail(mine, other):
        for part, a, b in zip(("requests", "answers", "audit records"), mine, other):
            if a != b:
                first = next((pair for pair in zip(a, b) if pair[0] != pair[1]),
                             (len(a), len(b))) if isinstance(b, list) else b
                return "%s: %s" % (part, json.dumps(first, ensure_ascii=False)[:600])
        return ""

    try:
        for label, policy, replies, calls, plain in _native_scenarios():
            key = "tools: %s" % label
            other = theirs(policy, replies, calls, plain)
            valid_sw = isinstance(other[0], list)
            found, mine = sec.load(key, ph)
            if not found:
                if book.mode == "bless" and valid_sw:
                    sec.bless(key, other, ph)
                    check_blessed("tools: %s (%d requests, %d audit records)"
                                  % (label, len(other[0]), len(other[2])), key)
                else:
                    check("tools: %s" % label, False,
                          "missing reference key %r in %s" % (key, sec.filename))
            else:
                full_label = "tools: %s (%d requests, %d audit records)" % (
                    label, len(mine[0]), len(mine[2]))
                if mine == other:
                    check(full_label, True)
                elif book.mode == "bless" and valid_sw:
                    sec.bless(key, other, ph)
                    check_blessed(full_label, key)
                else:
                    check(full_label, False, diff_detail(mine, other))
    finally:
        if os.path.exists(policy_path):
            os.remove(policy_path)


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


def check_native_browser(native, run, dumped_strict, work, book, ph, state, policy_path):
    """The browser tools: helpers in the kernel, host discovery, site policy, client and tools."""
    sec = book.section("check_native_browser")

    helpers_file = _read(os.path.join(ROOT, "app", "Sources", "CUAEngine", "browser-host.js"))
    helpers_dump = run("--debug-dump", "browser-helpers").stdout
    sec.compare(
        "it carries this engine's browser helpers, byte for byte",
        "it carries this engine's browser helpers, byte for byte",
        helpers_dump, ph,
        extra_ok=(isinstance(helpers_dump, bytes) and len(helpers_dump) > 0
                  and helpers_file == helpers_dump),
        detail="")

    expected_hosts = [expected for _, expected in URL_HOST_CASES]
    code, hosts, ok = dumped_strict("url-hosts", NATIVE_URLS)
    sec.compare(
        "a url means the site Chromium would load, to both",
        "a url means the site Chromium would load, to both (%d urls)" % len(URL_HOST_CASES),
        hosts, ph,
        extra_ok=(code == 0 and ok and hosts == expected_hosts),
        detail=lambda ours, got: [(url, want, got_py, got_sw)
                                  for (url, want), got_py, got_sw in zip(URL_HOST_CASES, ours, got or [])
                                  if got_py != want or got_sw != want][:3] or (len(ours), len(got or [])))

    raw_entries = [entry for entry, _ in HOST_PATTERN_CASES]
    expected_patterns = [expected for _, expected in HOST_PATTERN_CASES]
    code, dumped_patterns, ok = dumped_strict("host-patterns", raw_entries)
    theirs_patterns = ["refused" if p is None else p for p in (dumped_patterns or [])]
    sec.compare(
        "a browser list entry normalises or is refused alike",
        "a browser list entry normalises or is refused alike (%d entries)" % len(HOST_PATTERN_CASES),
        theirs_patterns, ph,
        extra_ok=(code == 0 and ok and isinstance(dumped_patterns, list)
                  and theirs_patterns == expected_patterns),
        detail=lambda ours, got: [(entry, want, got_py, got_sw)
                                  for (entry, want), got_py, got_sw in zip(HOST_PATTERN_CASES, ours, got)
                                  if got_py != want or got_sw != want][:3])

    check_native_browser_policy(dumped_strict, work, book, ph, state)
    check_native_browser_discovery(dumped_strict, work, book, ph)
    check_native_browser_client(dumped_strict, work, book, ph)
    check_native_browser_calls(native, work, book, ph, state, policy_path)
    check_native_browser_ways_in(native, run, work, book, ph, policy_path)


def check_native_browser_policy(dumped_strict, work, book, ph, state):
    """Which sites may be read and which driven, site by site."""
    sec = book.section("check_native_browser_policy")
    approvals_path = os.path.join(state, "approvals.json")
    now = int(time.time())

    with open(approvals_path, "w", encoding="utf-8") as fh:
        json.dump({"browser:write:approved.example": {"until": now + 600},
                   "browser:read:readonly.example": {"until": now + 600},
                   "browser:write:expired.example": {"until": now - 600},
                   "browser:read:": {"until": now + 600}}, fh)
    cases = [{"level": level, "url": url} for url in NATIVE_SITES for level in ("read", "write")]
    tabs = [{"id": number, "url": url, "title": "tab %d" % number}
            for number, url in enumerate(NATIVE_SITES, 1)] + [{"id": 99}]
    differing, missing, blessed, records = [], [], [], 0
    for number, stored in enumerate(NATIVE_BROWSER_POLICIES):
        key = "policy %02d" % number
        audit_path = os.path.join(work, "audit-sites-native-%d.jsonl" % number)
        code, theirs, ok = dumped_strict("browser-policy", {"policy": dict(stored, audit={"path": audit_path}),
                                                            "cases": cases, "tabs": tabs})
        sw_audit = _audit_records(audit_path)
        sw_entry = {"result": theirs, "audit": sw_audit}
        valid_sw = (code == 0 and ok and isinstance(theirs, dict))
        found, py_entry = sec.load(key, ph)
        if not found:
            records += len(sw_audit)
            if book.mode == "bless" and valid_sw:
                sec.bless(key, sw_entry, ph)
                blessed.append(key)
            else:
                missing.append(key)
        else:
            ours, py_audit = py_entry["result"], py_entry["audit"]
            records += len(py_audit)
            if not valid_sw or py_entry != sw_entry:
                if book.mode == "bless" and valid_sw:
                    sec.bless(key, sw_entry, ph)
                    blessed.append(key)
                else:
                    wrong = [pair for pair in zip(ours["cases"], (theirs or {}).get("cases") or [])
                             if pair[0] != pair[1]][:1]
                    differing.append((stored, wrong or [pair for pair in zip(py_audit, sw_audit)
                                                        if pair[0] != pair[1]][:1]
                                      or (ours["hidden"], (theirs or {}).get("hidden"))))
    os.remove(approvals_path)
    label = ("a site may be read or driven alike, refused in the same words (%d policies, %d questions, "
             "%d audit records)" % (len(NATIVE_BROWSER_POLICIES), len(cases), records))
    if missing:
        check(label, False, "missing reference key(s): " + ", ".join(missing[:3]))
    elif blessed and not differing:
        check_blessed(label, blessed)
    else:
        check(label, not differing, differing[:1])

    # Explicit security assertions: backslash authority and trailing/uppercase host do not bypass lists.
    allow_x = {"mode": "allowlist", "browser": {"write": ["x.example"]}}
    code, sw_bypass, ok = dumped_strict("browser-policy", {
        "policy": allow_x,
        "cases": [{"level": "write", "url": "https://bank.example\\@x.example/"}],
        "tabs": []})
    sw_case = ((sw_bypass or {}).get("cases") or [{}])[0]
    sw_bypass_msg = (sw_case.get("outcome") or {}).get("denied")
    sec.compare(
        "allowlist write x.example refuses backslash-@ URL",
        "allowlist write x.example refuses https://bank.example\\@x.example/ on both engines",
        sw_bypass_msg, ph,
        extra_ok=(code == 0 and ok and sw_bypass_msg is not None
                  and "bank.example is not on the browser write list" in sw_bypass_msg
                  and sw_case.get("host") == "bank.example" and sw_case.get("allowed") is None),
        detail=lambda ours, _got: (ours, sw_case))

    deny_bank = {"mode": "open", "browser": {"deny": ["bank.example"]}}
    deny_urls = ["https://bank.example./x", "https://BANK.example:443/",
                 "https://bank.example\\@x.example/"]
    code, sw_deny, ok = dumped_strict("browser-policy", {
        "policy": deny_bank,
        "cases": [{"level": "write", "url": u} for u in deny_urls],
        "tabs": []})
    sw_deny_cases = (sw_deny or {}).get("cases") or []
    sw_denials = [(c.get("outcome") or {}).get("denied") for c in sw_deny_cases]
    sec.compare(
        "deny bank.example denies trailing-dot, uppercase-with-port and backslash-@ URLs",
        "deny bank.example denies trailing-dot, uppercase-with-port and backslash-@ URLs on both",
        sw_denials, ph,
        extra_ok=(code == 0 and ok and len(sw_deny_cases) == len(deny_urls)
                  and all(d and "bank.example is on the browser deny list" in d for d in sw_denials)
                  and all(c.get("host") == "bank.example" and c.get("allowed") is False
                          for c in sw_deny_cases)),
        detail=lambda ours, _got: (ours, sw_deny_cases))

    # Follow-up F: leading dot in deny list matches host and subdomains (no fail-open).
    dot_deny = {"mode": "open", "browser": {"deny": [".bank.example"]}}
    dot_urls = ["https://bank.example/", "https://login.bank.example/"]
    dot_cases = [{"level": "read", "url": u} for u in dot_urls]
    dot_tabs = [{"id": 1, "url": "https://bank.example/"}, {"id": 2, "url": "https://ok.example/"}]
    code, sw_dot, ok = dumped_strict("browser-policy", {
        "policy": dot_deny, "cases": dot_cases, "tabs": dot_tabs})
    dot_extra = (code == 0 and ok and isinstance(sw_dot, dict)
                 and len(sw_dot.get("cases") or []) == len(dot_urls)
                 and all(c.get("allowed") is False and "bank.example is on the browser deny list"
                         in (c.get("outcome") or {}).get("denied", "")
                         for c in sw_dot.get("cases") or [])
                 and len(sw_dot.get("shown") or []) == 1 and sw_dot.get("hidden") == 1)
    sec.compare(
        "a deny entry with a leading dot strips the dot and denies both apex and subdomain",
        "a deny entry with a leading dot strips the dot and denies both apex and subdomain",
        sw_dot, ph, extra_ok=dot_extra)

    # Follow-up D: wildcard hosts ('*', '*.x.example') are never allowed, asked, or listed.
    star_msg = "Browser access is not allowed: a page whose host contains '*' cannot be approved or driven."
    star_urls = ["https://*/", "https://*.x.example/", "https://foo*bar.example/"]
    star_tabs = [{"id": 1, "url": "https://*/"}, {"id": 2, "url": "https://*.x.example/"},
                 {"id": 3, "url": "https://ok.example/"}]
    star_cases = [{"level": lvl, "url": u} for u in star_urls for lvl in ("read", "write")]
    star_policies = ({"mode": "open"},
                     {"mode": "allowlist", "browser": {"read": ["*"], "write": ["*", "*.x.example"]}},
                     {"mode": "ask", "browser": {"deny": ["bank.example"]}})
    with open(approvals_path, "w", encoding="utf-8") as fh:
        json.dump({"browser:write:*": {"until": now + 600},
                   "browser:write:*.x.example": {"until": now + 600}}, fh)
    try:
        sw_stars, star_ok, star_detail = [], True, None
        for pol in star_policies:
            code, sw_star, ok = dumped_strict("browser-policy", {
                "policy": pol, "cases": star_cases, "tabs": star_tabs})
            sw_stars.append(sw_star)
            if code != 0 or not ok or not isinstance(sw_star, dict):
                star_ok, star_detail = False, (pol, sw_star)
                continue
            for case in sw_star.get("cases") or []:
                if case.get("allowed") is not None or case.get("outcome") != {"denied": star_msg}:
                    star_ok, star_detail = False, (pol, case)
                    break
            if any("*" in (t.get("url") or "") for t in (sw_star.get("shown") or [])):
                star_ok, star_detail = False, (pol, sw_star)
        # Deny check still comes BEFORE wildcard refusal.
        deny_star_pol = {"mode": "open", "browser": {"deny": ["x.example"]}}
        code_d, sw_deny_star, ok_d = dumped_strict("browser-policy", {
            "policy": deny_star_pol,
            "cases": [{"level": "read", "url": "https://*.x.example/"}], "tabs": []})
        deny_star_case = ((sw_deny_star or {}).get("cases") or [{}])[0]
        deny_star_ok = (code_d == 0 and ok_d and deny_star_case.get("allowed") is False
                        and "*.x.example is on the browser deny list"
                        in (deny_star_case.get("outcome") or {}).get("denied", ""))
        sec.compare(
            "hosts containing '*' are refused in every mode and omitted from readable_tabs, after deny",
            "hosts containing '*' are refused in every mode and omitted from readable_tabs, after deny",
            sw_stars, ph,
            extra_ok=(star_ok and deny_star_ok),
            detail=lambda ours, got: star_detail or deny_star_case or (ours, got))
    finally:
        if os.path.exists(approvals_path):
            os.remove(approvals_path)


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


def check_native_browser_discovery(dumped_strict, work, book, ph):
    """Where the plugin is and which extension hosts are running, from scratch homes and lsof text."""
    sec = book.section("check_native_browser_discovery")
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
    listed_main = None
    try:
        self_pid, child_pid = str(os.getpid()), str(child.pid)
        self_app, child_app = _parent_app(os.getpid()), _parent_app(child.pid)
        browser_apps = sorted(set(name for name in (self_app, child_app) if name))
        ph_disc = ph.extend(
            exact={"{{PID}}": self_pid, "{{CHILD_PID}}": child_pid},
            values={"SELF_APP": self_app, "CHILD_APP": child_app, "BROWSER_APPS": browser_apps})
        printed = _lsof(sockets, [
            (child.pid, "ChatGPT for Chrome", ["old.sock", "twin-a.sock"]),
            (os.getpid(), "codex-chrome-native-HOST", ["new.sock", "twin-b.sock", "notes.txt"]),
            (2, "node", ["other.sock"]), ("x", "Extension-Host helper", ["missing.sock"])])

        def tag_parents(entry, directory):
            """Tag parent-app values by the socket holder's pid so 3.9 ('Xcode'), 3.14
            ('Python') and headless runners (None) share one deterministic record."""
            tagged = dict(entry)
            holders = entry.get("holders") or {}
            try:
                sock_names = [n for n in os.listdir(directory) if n.endswith(".sock")]
            except OSError:
                sock_names = []
            host_pids = []
            for n in sock_names:
                p = os.path.join(directory, n)
                held = holders.get(p)
                if held and any(m in (held[0] or "").lower()
                                for m in ("for chrome", "extension-host", "codex-chrome-native-host")):
                    host_pids.append(held[1])
            browsers = list(entry.get("browsers") or [])
            if len(browsers) == len(host_pids):
                new_browsers = []
                for val, pid in zip(browsers, host_pids):
                    if pid == self_pid and val == self_app:
                        new_browsers.append(_PlaceholderTag("SELF_APP"))
                    elif pid == child_pid and val == child_app:
                        new_browsers.append(_PlaceholderTag("CHILD_APP"))
                    else:
                        new_browsers.append(val)
                tagged["browsers"] = new_browsers
            report = dict(entry.get("report") or {})
            if report.get("browserHosts", 0) > 0 and report.get("browserApps") == browser_apps:
                report["browserApps"] = _PlaceholderTag("BROWSER_APPS")
            tagged["report"] = report
            return tagged

        differing, missing, blessed = [], [], []
        dir_cases = (("sockets", sockets, printed), ("sockets/", sockets + "/", printed),
                     ("nowhere", os.path.join(work, "nowhere"), printed), ("empty-lsof", sockets, ""))
        for label, home in homes:
            for dir_tag, directory, text in dir_cases:
                key = "%s :: %s" % (label, dir_tag)
                code, theirs, ok = dumped_strict("browser-discovery", {"lsof": text, "directory": directory},
                                                 env=dict(os.environ, HOME=home))
                valid_sw = (code == 0 and ok and isinstance(theirs, dict))
                if home == listed and dir_tag == "sockets":
                    listed_main = theirs
                found, ours = sec.load(key, ph_disc)
                if not found:
                    if book.mode == "bless" and valid_sw:
                        sec.bless(key, tag_parents(theirs, directory), ph_disc)
                        blessed.append(key)
                    else:
                        missing.append(key)
                elif not valid_sw or ours != theirs:
                    if book.mode == "bless" and valid_sw:
                        sec.bless(key, tag_parents(theirs, directory), ph_disc)
                        blessed.append(key)
                    else:
                        differing.append((label, directory, ours, theirs))
    finally:
        child.kill()
        child.wait()
    found = (listed_main or {}).get("plugin")
    running = (listed_main or {}).get("sockets") or []
    behind = (listed_main or {}).get("browsers") or []
    order = [os.path.basename(path) for path in running]
    disc_label = "the plugin and the running extension hosts are found alike (%d homes)" % len(homes)
    if missing:
        check(disc_label, False, "missing reference key(s): " + ", ".join(missing[:3]))
    elif blessed and not differing:
        check_blessed(disc_label, blessed)
    else:
        check(disc_label, not differing, differing[:1])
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
    code, uni_sw, ok = dumped_strict("browser-discovery", {"lsof": uni_lsof, "directory": uni_sockets},
                                     env=dict(os.environ, HOME=listed))
    uni_sw_sockets = sorted((uni_sw or {}).get("sockets") or [])
    sec.compare(
        "extension host name matching agrees on combining marks and ZWJ",
        "extension host name matching agrees on combining marks and ZWJ",
        uni_sw_sockets, ph,
        extra_ok=(code == 0 and ok and len(uni_sw_sockets) == 3),
        detail=lambda ours, _got: (ours, uni_sw))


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


def check_native_browser_client(dumped_strict, work, book, ph):
    """The client of the extension host against lists in place of a kernel."""
    sec = book.section("check_native_browser_client")
    sockets = os.path.join(work, "client-sockets")
    os.makedirs(sockets)
    for age, name in enumerate(("first.sock", "second.sock")):
        with open(os.path.join(sockets, name), "w"):
            pass
        os.utime(os.path.join(sockets, name), (1700000000 + age, 1700000000 + age))
    hosts = _lsof(sockets, [(os.getpid(), "ChatGPT for Chrome", ["first.sock", "second.sock"])])

    def diff_detail(ours, theirs, stopped):
        for part in ("results", "evals", "slept", "log", "kernels", "closed"):
            a, b = ours.get(part), theirs.get(part)
            if a != b:
                first = next((pair for pair in zip(a, b) if pair[0] != pair[1]), (a, b)) if isinstance(
                    a, list) and isinstance(b, list) else (a, b)
                return "%s: %s" % (part, json.dumps(first, ensure_ascii=False)[:600])
        return stopped

    hint_found, hint_meta = sec.load("constants: host_hint", ph)

    for label, script, steps in _native_client_scenarios():
        key = "browser client: %s" % label
        printed = script.get("lsof", hosts)
        printed = [hosts if text == "@hosts" else text for text in printed] if isinstance(
            printed, list) else printed
        script = dict(script, lsof=printed, directory=sockets)
        code, raw_theirs, ok = dumped_strict("browser-client", dict(script, steps=steps))
        theirs = dict(raw_theirs or {})
        stopped = theirs.pop("stopped", None)
        valid_sw = (code == 0 and ok and isinstance(raw_theirs, dict) and stopped == [])
        found, ours = sec.load(key, ph)
        if not found:
            if book.mode == "bless" and valid_sw:
                sec.bless(key, theirs, ph)
                ours = theirs
                found = True
                check_blessed("browser client: %s (%d steps, %d scripts run)"
                              % (label, len(steps), len(theirs["evals"])), key)
            else:
                check("browser client: %s" % label, False,
                      "missing reference key %r in %s" % (key, sec.filename))
        else:
            full_label = "browser client: %s (%d steps, %d scripts run)" % (
                label, len(steps), len(ours["evals"]))
            if ours == theirs and valid_sw:
                check(full_label, True)
            elif book.mode == "bless" and valid_sw:
                sec.bless(key, theirs, ph)
                ours = theirs
                check_blessed(full_label, key)
            else:
                check(full_label, False, diff_detail(ours, theirs, stopped))
        if not found:
            continue
        if label == "with no host running there is a hint, immediately and with no sleep":
            hint_label = "  HOST_HINT is not treated as flapping (no sleep on info, tabs, or tab_context)"
            sw_hint_ok = (theirs.get("slept") == []
                          and theirs.get("results", [None] * 3)[:3]
                          == [{"error": BROWSER_HOST_HINT, "browser": True}] * 3)
            if not hint_found:
                if book.mode == "bless" and sw_hint_ok:
                    hint_meta = {"hint": BROWSER_HOST_HINT, "flapping": False}
                    sec.bless("constants: host_hint", hint_meta, ph)
                    check_blessed(hint_label, "constants: host_hint")
                else:
                    check(hint_label, False,
                          "missing reference key 'constants: host_hint' in %s" % sec.filename)
            else:
                hint_ok = (hint_meta == {"hint": BROWSER_HOST_HINT, "flapping": False}
                           and ours["slept"] == [] and sw_hint_ok
                           and ours["results"][:3] == [{"error": BROWSER_HOST_HINT, "browser": True}] * 3)
                if not hint_ok and book.mode == "bless" and sw_hint_ok:
                    hint_meta = {"hint": BROWSER_HOST_HINT, "flapping": False}
                    sec.bless("constants: host_hint", hint_meta, ph)
                    check_blessed(hint_label, "constants: host_hint")
                else:
                    check(hint_label, hint_ok, (hint_meta, ours["slept"], ours["results"][:3]))
        if label == "attach carries a network policy, and a refused one is named without its words":
            attaches = [ran["code"] for ran in theirs.get("evals") or []
                        if "__cuaHostCall(\"attach\"" in ran["code"]]
            check("  attach asks for an empty network policy (the extension refuses attach without one)",
                  len(attaches) == 2 and all("{\"tabId\": 6, \"networkPolicy\": {\"constraints\": []}}" in code
                                             for code in attaches), attaches[:1])
            check("  a refused network policy is its own error class",
                  (theirs.get("results") or [{}])[0].get("error") == "attach: network policy refused"
                  and "SECRET_" not in json.dumps(theirs), json.dumps((theirs.get("results") or [{}])[0])[:200])
        if label in ("a kernel that fails is not taken for a host that flaps",
                     "attach carries a network policy, and a refused one is named without its words",
                     "host replies and errors never leak page text, urls or tab ids"):
            blob = json.dumps({"ours": {"results": ours["results"], "log": ours["log"]},
                               "theirs": {"results": theirs.get("results"), "log": theirs.get("log")}})
            leaked = [needle for needle in ("SECRET_", "4242", "bank.example") if needle in blob]
            check("  no secret, url or tab id leaks into client results or logs (%s)" % label,
                  not leaked, (leaked, blob[:400]))
        if label == "host replies and errors never leak page text, urls or tab ids":
            r3, r4 = theirs["results"][3]["value"], theirs["results"][4]["value"]
            check("  tab_context honours page truncated flag even with 40000 code points (emoji)",
                  r3["truncated"] is True and len(r3["text"]) == 40000
                  and r4["truncated"] is False and len(r4["text"]) == 40000, (r3["truncated"], r4["truncated"]))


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
    return BROWSER_HOST_HINT


def check_native_browser_calls(native, work, book, ph, state, policy_path):
    """Every browser tool against a stand-in for the browser: calls, answers and audit records."""
    sec = book.section("check_native_browser_calls")
    approvals_path = os.path.join(state, "approvals.json")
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
        with open(policy_path, "w", encoding="utf-8") as fh:
            json.dump(dict({"audit": {"path": path}}, **policy), fh)
        return path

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

    def diff_detail(mine, other):
        for part, a, b in zip(("asked of the browser", "answers", "audit records"), mine, other):
            if a != b:
                first = next((pair for pair in zip(a, b) if pair[0] != pair[1]),
                             (len(a), len(b))) if isinstance(b, list) else b
                return "%s: %s" % (part, json.dumps(first, ensure_ascii=False)[:600])
        return ""

    try:
        for label, policy, script, calls, one_shot, where in _native_browser_scenarios(home, bare):
            key = "browser tools: %s" % label
            approvals = "remembered" in label
            if approvals:
                with open(approvals_path, "w", encoding="utf-8") as fh:
                    json.dump(remembered, fh)
            other = theirs(policy, script, calls, one_shot, where)
            valid_sw = isinstance(other[0], list)
            found, mine = sec.load(key, ph)
            if not found:
                if book.mode == "bless" and valid_sw:
                    sec.bless(key, other, ph)
                    mine = other
                    found = True
                    check_blessed("browser tools: %s (%d calls, %d asked of the browser, %d audit records)"
                                  % (label, len(calls), len(other[0]), len(other[2])), key)
                else:
                    check("browser tools: %s" % label, False,
                          "missing reference key %r in %s" % (key, sec.filename))
            else:
                full_label = ("browser tools: %s (%d calls, %d asked of the browser, %d audit records)"
                              % (label, len(calls), len(mine[0]), len(mine[2])))
                if mine == other:
                    check(full_label, True)
                elif book.mode == "bless" and valid_sw:
                    sec.bless(key, other, ph)
                    mine = other
                    check_blessed(full_label, key)
                else:
                    check(full_label, False, diff_detail(mine, other))
            if approvals and os.path.exists(approvals_path):
                os.remove(approvals_path)
            if not found:
                continue
            if label in ("url differentials do not open browser_navigate",
                         "deny bank.example stops trailing-dot and uppercase-port navigation"):
                check("  and none of those navigations reaches the browser",
                      all(ans["isError"] for ans in mine[1])
                      and all(ans["isError"] for ans in other[1])
                      and not [op for op in mine[0] + other[0] if op.get("op") == "navigate"],
                      (mine[0], mine[1]))
            if label == "navigation that lands on a site that may not be read":
                landed = [ans["blocks"][0] for ans in other[1]]
                check("  a landing that may not be read names only its site: no url, no title",
                      [page.get("url") for page in landed[:2]] == ["http://example.org/next",
                                                                  "https://github.com/login"]
                      and [page.get("host") for page in landed[2:]] == ["elsewhere.example", "bank.example",
                                                                       "", "", ""]
                      and not any("url" in page or "title" in page for page in landed[2:])
                      and all("only its site is shown" in page.get("hint", "") for page in landed[2:]),
                      json.dumps(landed)[:400])
            if label == "wildcard hosts are refused for every browser tool and hidden from tabs":
                tabs_out = other[1][0]["blocks"][0]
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
        if os.path.exists(policy_path):
            os.remove(policy_path)


def check_native_browser_ways_in(native, run, work, book, ph, policy_path):
    """What a browser tool does before it needs a browser, through the real ways in: one
    call from the command line, and an MCP session whose policy file breaks under it.

    These are the engines themselves and no stand-in, so nothing here may get as far
    as a browser even if a refusal were lost: every call is one that is refused on
    its arguments or lets go of nothing, the policy switches the browser tools off
    behind that, and the home folder has no runtime to start a kernel from."""
    sec = book.section("check_native_browser_ways_in")
    env = dict(os.environ, HOME=os.path.join(work, "homes", "none"), CUA_DAEMON_IDLE="0")
    path = policy_path
    off = "The browser is on the local deny list (%s)." % path
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"deny": ["Browser"]}, fh)
    try:
        asked = [("browser_claim_tab", {"tab_id": "1"}), ("browser_release", {}),
                 ("browser_navigate", {"tab_id": "1", "url": "chrome://settings"}),
                 ("browser_click", {"tab_id": "1", "selector": ""}), ("browser_tabs", {}),
                 ("browser_tab_context", {"tab_id": "1"})]

        def run_cli_calls(program):
            said = []
            for tool, arguments in asked:
                done = run(program=program + ["--call", tool, "--json", json.dumps(arguments)], env=env)
                try:
                    said.append((done.returncode, _payload_text(json.loads(done.stdout.decode("utf-8")))))
                except ValueError:
                    said.append((done.returncode, done.stderr.decode("utf-8", "replace")[-200:]))
            return said

        theirs = run_cli_calls([native])
        cli_extra = ([code for code, _ in theirs] == [1, 0, 1, 1, 1, 1]
                     and theirs[0][1].startswith("browser_claim_tab needs a long-running MCP server")
                     and json.loads(theirs[1][1]) == {"released": []}
                     and [text for _, text in theirs[2:]] == ["url must be an absolute http(s) URL",
                                                              "selector is required", off, off])
        sec.compare(
            "one call from the command line",
            "one call from the command line: no tab can be held, and nothing is left to release",
            theirs, ph, extra_ok=cli_extra,
            detail=lambda ours, got: [pair for pair in zip(ours, got) if pair[0] != pair[1]][:1] or got)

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

        def run_mcp_session(program):
            said = run(program=program, sent=sent, env=env)
            texts = {}
            for line in said.stdout.decode("utf-8").split("\n"):
                if line.strip():
                    message = json.loads(line)
                    texts[message.get("id")] = (bool((message.get("result") or {}).get("isError")),
                                                _first_text(message))
            return (said.returncode, texts)

        sw_session = run_mcp_session([native])
        told = sw_session[1]
        mcp_extra = (sw_session[0] == 0
                     and json.loads((told.get(2) or (0, "null"))[1]) == {"released": []}
                     and [told.get(number) for number in range(3, 13)] == [(True, text) for text in (
                         "tab_id is required", "tab_id is required", "selector is required", "url is required",
                         "url must be an absolute http(s) URL", "url must be an absolute http(s) URL",
                         off, off, off, off)])
        sec.compare(
            "an MCP session: browser tool refused before browser is looked for",
            "an MCP session: a browser tool is refused on its arguments, or by the policy, before a "
            "browser is looked for (%d calls)" % (len(messages) - 2),
            sw_session, ph, extra_ok=mcp_extra,
            detail=lambda ours, got: [(key, ours[1].get(key), got[1].get(key)) for key in sorted(got[1])
                                      if ours[1].get(key) != got[1].get(key)][:1] or got[1])

        def run_broken_policy(program):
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
            return said

        sw_heard = run_broken_policy([native])
        stopped = "Nothing runs until the policy file is fixed."
        broken_extra = (len(sw_heard) == 4 and sw_heard[1:3] == [stopped, stopped]
                        and json.loads(sw_heard[0] or "null") == {"released": []}
                        == json.loads(sw_heard[3] or "null"))
        sec.compare(
            "a policy file that breaks stops every tool but the one that lets tabs go",
            "a policy file that breaks stops every tool but the one that lets tabs go",
            sw_heard, ph, extra_ok=broken_extra)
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


def check_native_stdio(run, book, ph):
    """A whole MCP session over stdio, none of it reaching the service."""
    sec = book.section("check_native_stdio")
    sent = ("\n".join(json.dumps(message) for message in NATIVE_MCP)
            + "\nnot json\n\n").encode("utf-8")

    def run_session(program):
        said = run(program=program, sent=sent)
        answers = {}
        for line in said.stdout.decode("utf-8").split("\n"):
            if line.strip():
                message = json.loads(line)
                (message.get("error") or {}).pop("data", None)
                answers[str(message.get("id"))] = message
        return said.returncode, answers

    theirs_code, theirs = run_session(None)
    expected_ids = sorted(str(m["id"]) for m in NATIVE_MCP
                          if isinstance(m, dict) and "id" in m and "method" in m)
    label = ("an MCP session gets the same answers from both: handshake, tools, errors (%d answers)"
             % len(theirs))
    invariant_ok = (theirs_code == 0 and sorted(theirs) == expected_ids)

    missing, differing, blessed = [], [], []

    def check_part(key, got_val, allow_bless=True):
        found, want = sec.load(key, ph)
        if not found:
            if book.mode == "bless" and allow_bless and invariant_ok:
                sec.bless(key, got_val, ph)
                blessed.append(key)
            else:
                missing.append(key)
        elif want != got_val:
            if book.mode == "bless" and allow_bless and invariant_ok:
                sec.bless(key, got_val, ph)
                blessed.append(key)
            else:
                differing.append((key, want, got_val))

    check_part("returncode", theirs_code)
    for msg_id in expected_ids:
        check_part("answer id=%s" % msg_id, theirs.get(msg_id), allow_bless=(msg_id in theirs))
    if missing:
        check(label, False, "missing reference key(s): " + ", ".join(missing[:3]))
    elif blessed and not differing and invariant_ok:
        check_blessed(label, blessed)
    else:
        check(label, not differing and invariant_ok, differing[:1] or (theirs_code, sorted(theirs)))


def check_native_daemon(run, book, ph, state):
    """The resident CLI daemon: stale-build handoff, settings digest, and --stop-daemon."""
    sec = book.section("check_native_daemon")
    sock_path = os.path.join(state, "daemon.sock")
    if len(sock_path.encode("utf-8")) > SOCKET_PATH_MAX:
        print("      (the temporary folder is too deep for a unix socket; the daemons are not compared)")
        return
    env = dict(os.environ, CUA_DAEMON_IDLE="30")
    asked = ("--call", "get_app_state", "--json", "{}")

    def resident():
        return (_daemon_ping(sock_path) or {}).get("pid")

    def called():
        said = run(*asked, env=env)
        try:
            payload = json.loads(said.stdout.decode("utf-8"))
        except ValueError:
            payload = {}
        text = str(((payload.get("content") or [{}])[0]).get("text"))
        return (said.returncode, payload.get("isError"), text), resident()

    foreign = None
    try:
        first, swift = called()
        again, same = called()
        call_extra = (first == again == (1, True, "app is required") and bool(swift) and same == swift)

        found_call, want_call = sec.compare(
            "call result",
            "its --call is served by a resident process of its own, which stays",
            first, ph, extra_ok=call_extra,
            detail=lambda _ours, _got: (first, again, swift, same))
        stale_reply = _daemon_ask(sock_path, {
            "tool": "get_app_state", "arguments": {},
            "settings": _daemon_settings_digest(env), "build": "foreign-replay-build"})
        swift_gone = _daemon_wait_gone(sock_path)
        foreign = _ForeignDaemon(sock_path)
        foreign.start()
        foreign_pid = resident()
        sec.compare(
            "stale refusal",
            "this engine's caller is turned away by it and starts this engine's own",
            stale_reply, ph,
            extra_ok=(stale_reply == {"refused": "stale"} and swift_gone
                      and bool(foreign_pid) and foreign_pid != swift),
            detail=lambda ours, got: (ours, got, swift, foreign_pid))
        back, swift_again = called()
        foreign.close()
        foreign = None
        want_back = want_call if found_call else (1, True, "app is required")
        check("and the other way round",
              back == first and back == want_back and swift_again
              and swift_again not in (swift, foreign_pid),
              (back, foreign_pid, swift_again))
        stopped = run("--stop-daemon", env=env)
        gone_after = resident() is None
        again_stopped = run("--stop-daemon", env=env)
        gone_still = resident() is None
        stop_label = "--stop-daemon ends it, and then there is none for either engine"
        sw_stopped = stopped.stdout.strip()
        sw_none = (again_stopped.returncode, again_stopped.stdout.strip())
        stop_invariant = (sw_stopped == b"daemon stopped" and gone_after
                          and sw_none == (0, b"no daemon is running") and gone_still)
        missing_stop, diff_stop, blessed_stop = [], [], []
        for k, got_v in (("stop-daemon stopped", sw_stopped), ("stop-daemon when none", sw_none)):
            f_k, w_k = sec.load(k, ph)
            if not f_k:
                if book.mode == "bless" and stop_invariant:
                    sec.bless(k, got_v, ph)
                    blessed_stop.append(k)
                else:
                    missing_stop.append(k)
            elif w_k != got_v:
                if book.mode == "bless" and stop_invariant:
                    sec.bless(k, got_v, ph)
                    blessed_stop.append(k)
                else:
                    diff_stop.append((k, w_k, got_v))
        if missing_stop:
            check(stop_label, False, "missing reference key(s): " + ", ".join(missing_stop))
        elif blessed_stop and not diff_stop and stop_invariant:
            check_blessed(stop_label, blessed_stop)
        else:
            check(stop_label, not diff_stop and stop_invariant, diff_stop or stopped.stdout)
    finally:
        if foreign is not None:
            foreign.close()
        _daemon_stop(sock_path)


# What a policy file may hold for --manage: the user's own document, written oddly.
MANAGE_FULL = ('{\n "note": "caf\\u00e9 \U0001F600 \\"q\\"", "screenshots_keep": 5,'
               ' "allow": ["TextEdit", "com.apple.Notes"], "mode": "ASK",\r\n'
               ' "approvals": {"timeout": 30, "prompt": "terminal", "persist": false, "extra": [1.50, 1e5, -0]},\n'
               ' "audit": {"enabled": true, "path": "", "keep": 1E2},\n'
               ' "browser": {"read": ["GitHub.com", "https://Example.org/a", " "], "write": ["*.Internal"],'
               ' "deny": ["bank.example", "bank.example"]},\n'
               ' "tiny": 1e-7, "deny": [], "screen_deny": ["Mail"], "a": {"b": 1, "a": 2}, "a": {"c": 0.1e1}}')
MANAGE_BROKEN = [b"{not json", b"", b"\xef\xbb\xbf{}", b"[1, 2", b'{"mode": "ask",\r\n "allow": [x]}',
                 b"\xff{}", b'{"a": "\xe4\xb8"}', b'{"a": "\\u12"}', b'{"a": 1,}']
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


def check_native_manage(native, work, book, ph, state, policy_path):
    """`--manage` on the recorded cases: answers, exit codes, refusals, written files and audit records.
    `--remove-agent` is never run: only what it would do is compared."""
    sec = book.section("check_native_manage")
    policy, approvals = policy_path, os.path.join(state, "approvals.json")
    audit = os.path.join(state, "audit.jsonl")
    custom = os.path.join(work, "custom-audit.jsonl")
    # A HOME of its own: the status looks for the service's socket and the dialog's lock under it.
    # No locale, as the console app starts it: Python then reads stdin's stray bytes as characters.
    env = {key: value for key, value in os.environ.items() if key not in ("LANG", "LC_ALL", "LC_CTYPE")}
    env["HOME"] = os.path.join(work, "manage-home")
    os.makedirs(env["HOME"], exist_ok=True)
    now = int(time.time())
    host_vals = _host_status_values(env, native)
    ph_manage = ph.extend(
        strings=[("{{NOW_PLUS_3600}}", str(now + 3600)),
                 ("{{NOW_MINUS_3600}}", str(now - 3600)),
                 ("gui/{{UID}}", "gui/%d" % os.getuid())],
        int_values={"NOW_PLUS_3600_INT": now + 3600, "NOW_MINUS_3600_INT": now - 3600},
        values=host_vals)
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

    def tag_host(operation, entry):
        """Tag live machine-state fields in status/vendor answers so the reference file is
        portable across Macs and CI while still verifying live host agreement in replay."""
        answer = entry.get("answer")
        if not isinstance(answer, dict):
            return entry
        tagged = dict(answer)
        if operation == "status":
            for field, pname in (("codexApp", "HOST_CODEX_APP"),
                                 ("codexAppRunning", "HOST_CODEX_RUNNING"),
                                 ("launchAgentLoaded", "HOST_AGENT_LOADED"),
                                 ("approvalDialog", "HOST_APPROVAL_DIALOG")):
                if field in tagged and tagged[field] == host_vals[pname]:
                    tagged[field] = _PlaceholderTag(pname)
        elif operation == "vendor":
            if "copySource" in tagged and tagged["copySource"] == host_vals["HOST_COPY_SOURCE"]:
                tagged["copySource"] = _PlaceholderTag("HOST_COPY_SOURCE")
            if "arch" in tagged and tagged["arch"] == ph.values["HOST_ARCH"]:
                tagged["arch"] = _PlaceholderTag("HOST_ARCH")
        return dict(entry, answer=tagged)

    def run_one(program, case):
        operation, sent = case["op"], case.get("sent")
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
            return {"code": done.returncode, "answer": normal(operation, answer),
                    "policy": _read(written), "policy.tmp": os.path.lexists(written + ".tmp"),
                    "approvals": _read(approvals),
                    "audit": _audit_records(audit) + _audit_records(custom)}
        finally:
            if undo:
                undo()

    def shape_case(case, entry):
        if case.get("answer") is False:
            # Python writes these numbers back as they were; this engine's answer is plain
            # JSON, which has no infinity and no integer that long. The file must agree.
            return dict(entry, answer=(entry["answer"] or {}).get("ok"))
        return entry

    def compare(label, cases):
        group_key = "--manage %s" % label
        check_label = "--manage %s: the same from both (%d cases)" % (label, len(cases))
        differing, unchanged_bad = [], []
        sw_map = {}
        for case in cases:
            theirs = run_one([native], case)
            if case.get("crash"):
                theirs = dict(theirs, answer=None if theirs["answer"] == {
                    "ok": False, "error": case["crash"]} else theirs["answer"])
            if case.get("unchanged") and theirs["policy"] != _read_text(case.get("policy")):
                unchanged_bad.append((case["label"], "the policy file was changed"))
            theirs = shape_case(case, theirs)
            sw_map[case["label"]] = theirs
        found, loaded_map = sec.load(group_key, ph_manage)
        if not found:
            if book.mode == "bless" and not unchanged_bad:
                tagged_sw = {case["label"]: tag_host(case["op"], sw_map[case["label"]]) for case in cases}
                sec.bless(group_key, tagged_sw, ph_manage)
                check_blessed(check_label, group_key)
                return []
            check(check_label, False, "missing reference key %r in %s" % (group_key, sec.filename))
            return [("missing", group_key)]
        for case in cases:
            cl = case["label"]
            ours = loaded_map.get(cl)
            theirs = sw_map[cl]
            if ours != theirs:
                differing.append((cl, {key: ((ours or {}).get(key), theirs[key]) for key in theirs
                                       if (ours or {}).get(key) != theirs[key]} if isinstance(ours, dict)
                                  else (ours, theirs)))
        if differing and not unchanged_bad and book.mode == "bless":
            tagged_sw = {case["label"]: tag_host(case["op"], sw_map[case["label"]]) for case in cases}
            sec.bless(group_key, tagged_sw, ph_manage)
            check_blessed(check_label, group_key)
            return []
        all_diff = unchanged_bad + differing
        check(check_label, not all_diff,
              json.dumps(all_diff[:1], default=repr, ensure_ascii=False)[:900])
        return all_diff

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
    bad_sw = run_one([native], unreadable_case)
    expected_err = ("codex-computer-use: policy.browser.deny must contain host patterns or "
                    "http(s) URLs, got 'http://[::1/'")
    sec.compare(
        "policy-set refuses an unreadable browser entry",
        "policy-set refuses an unreadable browser entry in the same words and leaves the file untouched",
        bad_sw, ph_manage,
        extra_ok=(bad_sw["code"] == 1
                  and bad_sw["answer"] == {"ok": False, "error": expected_err}
                  and bad_sw["policy"] == _read_text(stored) and not bad_sw["audit"]))

    # Item 2 independent security check: invalid audit / approvals / browser fail startup, policy-set, policy-get.
    bad_nested = [{"audit": 5}, {"audit": {"path": 7}}, {"audit": {"enabled": "false"}},
                  {"approvals": {"persist": "false"}}, {"browser": {"deny": ""}}]

    def run_nested(prog):
        out = []
        for bad_pol in bad_nested:
            g = run_one(prog, {"label": "bad-nested-get", "op": "policy-get", "policy": text(bad_pol)})
            s = run_one(prog, {"label": "bad-nested-set", "op": "policy-set", "policy": stored,
                               "sent": bad_pol, "unchanged": True})
            put(policy, text(bad_pol))
            started = subprocess.run(prog, capture_output=True, timeout=30, env=env, input=b"")
            out.append({"get": g, "set": s,
                        "startup_refused": started.returncode != 0 and bool(started.stderr.strip())})
        return out

    sw_nested = run_nested([native])
    put(policy, None)
    nested_invariant = all(
        item["get"]["answer"] and item["get"]["answer"].get("error")
        and item["set"]["code"] == 1 and item["set"]["policy"] == _read_text(stored)
        and item["startup_refused"] for item in sw_nested)
    sec.compare(
        "invalid audit, approvals and browser shapes",
        "invalid audit, approvals and browser shapes fail startup, policy-set and policy-get on both engines",
        sw_nested, ph_manage,
        extra_ok=nested_invariant)
    put(policy, None)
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
    comb_case = {"label": "approvals combining", "op": "approvals", "approvals": comb_appr}
    comb_sw = run_one([native], comb_case)
    sec.compare(
        "manage approvals combining",
        "manage approvals agrees on browser: prefix followed by combining mark or ZWJ",
        comb_sw, ph_manage,
        extra_ok=all(item["kind"] == "browser"
                     for item in ((comb_sw.get("answer") or {}).get("approvals") or [])))

    # Independent security checks: only `"all": true` revokes everything, and duplicate keys revoke once.
    non_all = [{}, {"keys": None}, {"all": False}, {"all": 1}, {"all": "true"}]
    sw_non_all = [run_one([native], {"label": "refuse", "op": "approval-revoke", "sent": sent,
                                     "policy": base, "approvals": held_text}) for sent in non_all]
    non_all_ok = all(got["code"] == 1
                     and got["answer"] == {"ok": False, "error": 'pass {"keys": [...]} or {"all": true}'}
                     and got["approvals"] == held_text and not got["audit"] for got in sw_non_all)
    sec.compare(
        "approval-revoke refuses non-all",
        "approval-revoke refuses {}, {keys: null}, {all: false/1/'true'} without touching approvals.json",
        sw_non_all, ph_manage, extra_ok=non_all_ok)

    dup_case = {"label": "dup", "op": "approval-revoke", "sent": {"keys": ["é", "é", "absent"]},
                "policy": base, "approvals": held_text}
    dup_sw = run_one([native], dup_case)
    sec.compare(
        "approval-revoke duplicate key",
        "approval-revoke with a duplicate key removes and audits it once",
        dup_sw, ph_manage,
        extra_ok=(dup_sw["code"] == 0 and dup_sw["answer"] == {"ok": True, "removed": ["é"]}
                  and dup_sw["audit"] == [{"event": "approval_revoked", "target": "é"}]))
    put(policy, None)
    put(approvals, None)

    def _err_line(program, argv):
        done = subprocess.run(program + argv, capture_output=True, timeout=60, env=env,
                              stdin=subprocess.DEVNULL)
        lines = [line for line in done.stderr.splitlines() if line.strip()]
        tail = lines[-1] if lines else b""
        if tail.startswith(b"codex-computer-use: "):
            tail = tail[len(b"codex-computer-use: "):]
        return (done.returncode, tail)

    sw_bad_ops = [_err_line([native], argv) for argv in (["--manage", "nope"], ["--manage"])]
    sec.compare(
        "unknown --manage operation",
        "an operation that does not exist is refused by both, before anything runs",
        sw_bad_ops, ph_manage,
        extra_ok=([code for code, _ in sw_bad_ops] == [2, 2]
                  and b"invalid choice: 'nope' (choose from 'paths'" in sw_bad_ops[0][1]
                  and b"expected one argument" in sw_bad_ops[1][1]))

    # What --remove-agent would do, never by calling it.
    home = os.path.join(work, "agent-home")
    agents = os.path.join(home, "Library", "LaunchAgents")
    os.makedirs(agents)
    kept_home = os.environ.get("HOME")
    failure = str(OSError(13, os.strerror(13), "/x/it's.plist"))
    legacy = os.path.join(agents, LEGACY_AGENT_LABELS[0] + ".plist")
    current = os.path.join(agents, AGENT_LABEL + ".plist")
    layouts = ([], [legacy], [current], [legacy, current])
    sw_remove, sw_remove_ok = [], True
    try:
        os.environ["HOME"] = home
        for present in layouts:
            for path in (legacy, current):
                put(path, b"<plist/>" if path in present else None)
            done = subprocess.run([native, "--debug-dump", "remove-agent"], capture_output=True, timeout=60,
                                  env=dict(os.environ), input=json.dumps({"failure": failure}).encode("utf-8"))
            try:
                theirs = json.loads(done.stdout.decode("utf-8"))
            except ValueError:
                theirs = done.stderr[-300:]
                sw_remove_ok = False
            sw_remove.append(theirs)
    finally:
        if kept_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = kept_home
    sec.compare(
        "--remove-agent",
        "--remove-agent would unload and delete the same, and say the same (%d layouts; not run)" % 4,
        sw_remove, ph_manage,
        extra_ok=sw_remove_ok,
        detail=lambda ours, got: [(i, a, b) for i, (a, b) in enumerate(zip(ours, got)) if a != b][:1])

    # JSON, file, float and OS error wording as recorded.
    texts = [b'{"a":1,}', b"[1,]", b"[1,2", b'{"a" 1}', b'"\\u12"', b'"\\x"', b'"a\x01"', b"{", b"[", b"", b" ",
             b"\xef\xbb\xbf{}", b"{} x", b"nul", b"-", b"01", b"1.", b"1e", b"[1 2]", b'{"a":}', b"{1:2}", b'"abc',
             b'"\\ud83d\\ude00"', b'"\\ud83d\\ude0"', b'"\\ud83d\\uzz00"', b"[NaN, -Infinity]",
             b"Infinity", b'{"b": 1, "a": {"d": [], "c": {}}, "\xc3\xa9": "\\u200b\\u00a0\\u2028 \\u0001\\u007f"}',
             b'{"a": 1, "a": 2, "b": 3}', b'["it\'s", "say \\"x\\"", "both \' \\"", "\\\\", "\\/"]',
             b'\n\n  {"a"\n  : x}', b"[1.e3]", b"[1e+]", b"[.5]", b'{"a": 1 "b": 2}', b"[1, 2,, 3]",
             b'"tab\there"', b'{"\\u0000": 0}', b"[true, false, null, -3, 2.5]", b'"\\ud83d\\ude00']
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

    done = subprocess.run([native, "--debug-dump", "py-json"], capture_output=True, timeout=60, input=json.dumps(
        {"texts": [base64.b64encode(raw).decode("ascii") for raw in texts], "floats": floats, "errors": errors,
         "files": [base64.b64encode(raw).decode("ascii") for raw in files]}).encode("utf-8"))
    try:
        theirs = json.loads(done.stdout.decode("utf-8"))
        py_json_ok = done.returncode == 0 and isinstance(theirs, dict)
    except ValueError:
        theirs = {}
        py_json_ok = False
    total_cases = len(texts) + len(files) + len(floats) + len(errors)
    sec.compare(
        "py-json",
        "a JSON text, a file, a number and an OS error read as Python reads them (%d cases)" % total_cases,
        theirs, ph_manage,
        extra_ok=py_json_ok,
        detail=lambda ours, got: [(key, pair) for key in ours for pair in zip(ours[key], (got or {}).get(key) or [])
                                  if pair[0] != pair[1]][:2])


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
    "mNfr1v9t63BfgDtlw4C8lRvSY6uMggIXABDOCi3tS6k=", "QQ==QUJD",
]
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


def _ed25519_sign(seed, message):
    """(public key, signature) of `message` under the key `seed` stands for: RFC 8032's
    signing, done with pure-Python curve arithmetic. Only tests sign."""
    digest = hashlib.sha512(seed).digest()
    scalar = (int.from_bytes(digest[:32], "little") & ((1 << 254) - 8)) | (1 << 254)

    def encoded(point):
        return (point[1] | ((point[0] & 1) << 255)).to_bytes(32, "little")

    public = encoded(_ed25519_scalarmult(_ED25519_B, scalar))
    nonce = int.from_bytes(hashlib.sha512(digest[32:] + message).digest(), "little") % _ED25519_Q
    commitment = encoded(_ed25519_scalarmult(_ED25519_B, nonce))
    challenge = int.from_bytes(hashlib.sha512(commitment + public + message).digest(),
                               "little") % _ED25519_Q
    return public, commitment + ((nonce + challenge * scalar) % _ED25519_Q).to_bytes(32, "little")


def check_native_vendor(native, run, dumped, dumped_strict, work, book, ph):
    """The runtime: what the feed offers, which build is taken, whether an archive is
    OpenAI's, what is taken out of it, and how a tree is put in place and put back."""
    print("== the Swift engine agrees with this one on the runtime (offline)")
    names = ("HOME", "CODEX_APP_PATH", "CUA_FETCH_ARCHIVE_DIR")
    kept = {name: os.environ.get(name) for name in names}
    # A HOME of its own: the runtime the user has is never looked at, let alone replaced.
    home = os.path.join(work, "vendor-home")
    os.makedirs(home)
    home_tree = os.path.join(home, ".codex-computer-use", "vendor", "macos")
    os.environ.update(HOME=home, CODEX_APP_PATH=os.path.join(work, "installed", "ChatGPT.app"))
    os.environ.pop("CUA_FETCH_ARCHIVE_DIR", None)
    try:
        # The Codex app "installed on this Mac": the one in /Applications, if there is one,
        # is never the first that has what is looked for.
        _fake_codex(os.environ["CODEX_APP_PATH"])
        check_native_vendor_words(native, dumped_strict, work, book, ph)
        check_native_vendor_feed(run, dumped_strict, work, book, ph)
        check_native_vendor_signature(dumped_strict, work, book, ph)
        archive = check_native_vendor_archive(dumped_strict, work, book, ph)
        check_native_vendor_pipeline(run, dumped_strict, work, archive, book, ph)
        check_native_vendor_download(dumped_strict, work, archive, book, ph)
        check_native_vendor_trees(native, run, dumped, dumped_strict, work, book, ph)
        check_native_vendor_report(native, run, dumped, dumped_strict, work, book, ph, home_tree)
    finally:
        for name, value in kept.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def check_native_vendor_words(native, dumped_strict, work, book, ph):
    """The constants, and the way paths, numbers, dates and base64 are read."""
    sec = book.section("check_native_vendor_words")

    def tag_constants(val):
        if not isinstance(val, dict):
            return val
        tagged = dict(val)
        if tagged.get("arch") == ph.values["HOST_ARCH"]:
            tagged["arch"] = _PlaceholderTag("HOST_ARCH")
        if tagged.get("machine") == ph.values["HOST_MACHINE"]:
            tagged["machine"] = _PlaceholderTag("HOST_MACHINE")
        return tagged

    def theirs(env=None):
        code, said, ok = dumped_strict("vendor-constants", env=env)
        if code != 0 or not ok or not isinstance(said, dict):
            return {}, "(no entry)", False
        entry = said.get("entry") or "(no entry)"
        return dict({key: value.replace(entry, "<entry>") if isinstance(value, str) else value
                     for key, value in said.items()}, entry="<entry>"), entry, True

    said, entry, ok_const = theirs()
    named = shlex.split(entry) if ok_const else []
    const_extra = (ok_const and len(named) == 1 and os.path.samefile(named[0], native))
    sec.compare(
        "constants",
        "the feed, the pinned key, the team, the layout and the hints are the same",
        said, ph, extra_ok=const_extra, bless_val=tag_constants(said),
        detail=lambda ours, got: {key: (ours[key], got.get(key)) for key in ours if got.get(key) != ours[key]} or entry)
    check("runtime tools use absolute /usr/bin paths and hints name no removed flags or fallbacks",
          said.get("codesign") == "/usr/bin/codesign" and said.get("unzip") == "/usr/bin/unzip"
          and said.get("ditto") == "/usr/bin/ditto"
          and all(stale not in (said.get("hint") or "") and stale not in (said.get("missing") or "")
                  for stale in ("fall back to Codex", "--resume", "tools/fetch-vendor.py",
                                "--from-app", "--zip", "CODEX_CLI")),
          (said.get("codesign"), said.get("unzip"), said.get("ditto"), said.get("hint")))

    kept = os.path.join(work, "kept archives")
    os.environ["CUA_FETCH_ARCHIVE_DIR"] = kept
    try:
        sw_kept = theirs()[0].get("archiveDir")
        sec.compare(
            "archiveDir with CUA_FETCH_ARCHIVE_DIR",
            "archives are kept where CUA_FETCH_ARCHIVE_DIR says, else under the temporary folder",
            sw_kept, ph,
            extra_ok=(sw_kept == kept and said.get("archiveDir") != kept))
    finally:
        del os.environ["CUA_FETCH_ARCHIVE_DIR"]

    os.makedirs(os.path.join(work, "real", "inner"))
    os.symlink("real", os.path.join(work, "link"))
    os.symlink("loop-b", os.path.join(work, "loop-a"))
    os.symlink("loop-a", os.path.join(work, "loop-b"))
    paths = NATIVE_PATHS + [os.path.join(work, tail) for tail in (
        "link/inner/../inner", "link/missing/x/..", "real/../link/", "loop-a/x", "nothing/../link")]

    # Realpath resolves symlinks in CWD/CWD_PARENT too; deflate it with *_REAL so replay
    # still passes even if run from a symlinked working directory like /tmp/...
    cwd = os.getcwd()
    cwd_parent = os.path.dirname(cwd)
    ph_realpath = ph.extend(strings=[
        ("{{CWD_REAL}}", os.path.realpath(cwd)),
        ("{{CWD_PARENT_REAL}}", os.path.realpath(cwd_parent)),
    ])
    ph_realpath._deflate_strings = sorted(
        [(tok, val) for tok, val in ph_realpath.strings if tok not in ("{{CWD}}", "{{CWD_PARENT}}")]
        + [("{{CWD_REAL}}", os.path.realpath(cwd)), ("{{CWD_PARENT_REAL}}", os.path.realpath(cwd_parent))],
        key=lambda pair: -len(pair[1]))

    def deflate_paths(entries):
        out = []
        for item in entries:
            d = ph.deflate(item)
            if isinstance(item, dict) and isinstance(item.get("realpath"), str):
                d["realpath"] = ph_realpath.deflate_str(item["realpath"])
            out.append(d)
        return out

    code, said_paths, ok_paths = dumped_strict("vendor-paths", paths)
    paths_label = "a path is spelled and resolved the same, and a value quoted the same (%d paths)" % len(paths)
    valid_paths = (code == 0 and ok_paths and isinstance(said_paths, list))
    found_p, ours_paths = sec.load("vendor-paths", ph)
    if not found_p:
        if book.mode == "bless" and valid_paths:
            sec.data["vendor-paths"] = deflate_paths(said_paths)
            sec.dirty = True
            check_blessed(paths_label, "vendor-paths")
        else:
            check(paths_label, False, "missing reference key 'vendor-paths' in %s" % sec.filename)
    elif valid_paths and said_paths == ours_paths:
        check(paths_label, True)
    elif book.mode == "bless" and valid_paths:
        sec.data["vendor-paths"] = deflate_paths(said_paths)
        sec.dirty = True
        check_blessed(paths_label, "vendor-paths")
    else:
        check(paths_label, False, _first_difference(ours_paths, said_paths))

    code, said_dates, ok_dates = dumped_strict("vendor-dates", NATIVE_DATES)
    valid_dates = (code == 0 and ok_dates and isinstance(said_dates, list)
                   and 5 < said_dates.count(None) < len(said_dates) - 5)
    dates_none = said_dates.count(None) if isinstance(said_dates, list) else 0
    sec.compare(
        "vendor-dates",
        "a date in the feed is the same moment to both, and the same ones are no date (%d, %d none)"
        % (len(NATIVE_DATES), dates_none),
        said_dates, ph, extra_ok=valid_dates,
        detail=lambda ours, got: [triple for triple in zip(NATIVE_DATES, ours, got or [])
                                  if triple[1] != triple[2]][:3])

    code, said_b64, ok_b64 = dumped_strict("vendor-base64", NATIVE_BASE64)
    sec.compare(
        "vendor-base64",
        "base64 is read the same, strays and bad padding included",
        said_b64, ph,
        extra_ok=(code == 0 and ok_b64 and isinstance(said_b64, list)),
        detail=lambda ours, got: [triple for triple in zip(NATIVE_BASE64, ours, got or [])
                                  if triple[1] != triple[2]][:3])


def check_native_vendor_feed(run, dumped_strict, work, book, ph):
    """The appcast: what it holds, which build is picked, what --vendor-list and
    --dry-run print. The feed is the text above; nothing reads the real one."""
    sec = book.section("check_native_vendor_feed")
    feed = NATIVE_FEED.encode("utf-8")

    def parsed(payload):
        said = run("--debug-dump", "vendor-appcast", sent=payload)
        if said.returncode != 0:
            return "(exit %d)" % said.returncode
        try:
            data = json.loads(said.stdout.decode("utf-8"))
        except ValueError:
            return "(nothing printed)"
        if not isinstance(data, dict):
            return "(not an object)"
        if "releases" in data:
            return data["releases"]
        if "error" in data:
            return None
        return "(missing releases)"

    sw_releases = parsed(feed)
    main_extra = (isinstance(sw_releases, list) and len(sw_releases) == 8
                  and [r["build"] for r in sw_releases[:2]] == ["31000", "31001"])
    found_rel, releases = sec.compare(
        "parse_appcast main feed",
        "the feed is read the same: %d builds, newest first, the undated last"
        % (len(sw_releases) if isinstance(sw_releases, list) else 0),
        sw_releases, ph,
        extra_ok=main_extra,
        detail=lambda ours, got: _first_difference(ours, got))
    if not found_rel or not isinstance(releases, list):
        releases = sw_releases if isinstance(sw_releases, list) else []

    sw_odd = [parsed(payload) for payload in NATIVE_FEEDS]
    odd_valid = all(item is None or isinstance(item, list) for item in sw_odd)
    sec.compare(
        "parse_appcast odd feeds",
        "what is not a feed is not one to either, and odd ones read the same (%d, %d refused)"
        % (len(NATIVE_FEEDS), sw_odd.count(None)),
        sw_odd, ph, extra_ok=odd_valid,
        detail=lambda ours, got: [(p, a, b) for p, a, b in zip(NATIVE_FEEDS, ours, got) if a != b][:1])

    wanted = [("arm64", None, False), ("arm64", None, True), ("x64", None, True), ("x64", None, False),
              ("ARM64", None, False), ("riscv", None, False), ("arm64", "26.1001.1", False),
              ("arm64", "29000", False), ("arm64", "nope", False), ("arm64", "it's", False),
              ("arm64", 'say "x"', False), ("arm64", "", True), ("arm64", "26.1201.7", True),
              ("x64", "30866", False), ("", None, True)]
    pools = (releases, releases[2:], [r for r in releases if r["build"] != "30866"], [])
    sw_select, sw_select_ok = [], True
    for pool in pools:
        for arch, version, latest in wanted:
            code, said, ok = dumped_strict("vendor-select", {"releases": pool, "arch": arch,
                                                             "version": version, "latest": latest})
            if code != 0 or not ok or not isinstance(said, dict):
                sw_select_ok = False
            sw_select.append(said)

    sec.compare(
        "vendor-select",
        "the same build is picked, or refused in the same words: verified, newest, by version, "
        "by build number (%d cases)" % (4 * len(wanted)),
        sw_select, ph, extra_ok=sw_select_ok,
        detail=lambda ours, got: [(a, b) for a, b in zip(ours, got) if a != b][:1])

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
    sw_runs, sw_runs_ok = [], True
    default_dest = os.path.join(work, "by default")
    for argv in runs:
        code, said, ok = dumped_strict("vendor-feed", {"argv": argv, "appcast": NATIVE_FEED,
                                                       "dest": default_dest})
        if code != 0 or not ok or not isinstance(said, dict):
            sw_runs_ok = False
        sw_runs.append(said)
    sec.compare(
        "vendor-feed runs",
        "--vendor-list and --dry-run print the same, byte for byte, and say the same on the way "
        "(%d runs)" % len(runs),
        sw_runs, ph,
        extra_ok=(sw_runs_ok and not os.path.exists(dest) and not os.path.exists(archives)),
        detail=lambda ours, got: [(argv, a, b) for argv, a, b in zip(runs, ours, got) if a != b][:1])

    code_e, said_empty, ok_e = dumped_strict("vendor-feed", {"argv": ["--list"], "appcast": "<rss><channel/></rss>"})
    code_b, unread, ok_b = dumped_strict("vendor-feed", {"argv": ["--list"], "appcast": "<rss>"})
    lead = "fetch-vendor: could not read the appcast: "
    tail = "\n  If the Codex desktop app is already installed, copy its runtime with --install-vendor."
    sw_eb_ok = (code_e == 0 and ok_e and isinstance(said_empty, dict)
                and "contained no releases" in said_empty.get("died", "")
                and code_b == 0 and ok_b and isinstance(unread, dict)
                and unread.get("died", "").startswith(lead) and unread.get("died", "").endswith(tail)
                and unread.get("log") == said_empty.get("log")
                and "--zip" not in unread.get("died", "") and "--from-app" not in unread.get("died", ""))
    eb_label = "a feed with nothing in it, and one that cannot be read, stop both in the same words"
    f_e, want_empty = sec.load("vendor-feed empty", ph)
    f_b, want_broken = sec.load("vendor-feed broken", ph)
    got_broken = {"log": (unread or {}).get("log"),
                  "starts": (unread or {}).get("died", "").startswith(lead),
                  "ends": (unread or {}).get("died", "").endswith(tail)}
    miss_eb, diff_eb, bless_eb = [], [], []
    for k, found_k, want_k, got_k in (("vendor-feed empty", f_e, want_empty, said_empty),
                                      ("vendor-feed broken", f_b, want_broken, got_broken)):
        if not found_k:
            if book.mode == "bless" and sw_eb_ok:
                sec.bless(k, got_k, ph)
                bless_eb.append(k)
            else:
                miss_eb.append(k)
        elif want_k != got_k:
            if book.mode == "bless" and sw_eb_ok:
                sec.bless(k, got_k, ph)
                bless_eb.append(k)
            else:
                diff_eb.append((k, want_k, got_k))
    if miss_eb:
        check(eb_label, False, "missing reference key(s): " + ", ".join(miss_eb))
    elif bless_eb and not diff_eb and sw_eb_ok:
        check_blessed(eb_label, bless_eb)
    else:
        check(eb_label, not diff_eb and sw_eb_ok, diff_eb or (said_empty, unread))

    # Reuse the already-computed (pool=releases, arch="riscv") and (pool=no_30866, arch="arm64") refusals.
    no_arch = sw_select[wanted.index(("riscv", None, False))]
    no_verified = sw_select[2 * len(wanted) + wanted.index(("arm64", None, False))]
    check("feed refusal hints name only real CLI flags (no --from-app, --arch, --latest, --list)",
          isinstance(no_arch, dict) and isinstance(no_verified, dict)
          and all(stale not in no_arch.get("died", "") for stale in ("--from-app", "--arch"))
          and "--install-vendor" in no_arch.get("died", "")
          and all(stale not in no_verified.get("died", "") for stale in ("--latest", "--list"))
          and "--fetch-vendor latest" in no_verified.get("died", "")
          and "--vendor-list" in no_verified.get("died", ""),
          (no_arch, no_verified))

    def tag_feed_report(val):
        if isinstance(val, dict) and val.get("arch") == ph.values["HOST_ARCH"]:
            return dict(val, arch=_PlaceholderTag("HOST_ARCH"))
        return val

    code_r, said_rep, ok_r = dumped_strict("vendor-feed-report", {"appcast": NATIVE_FEED})
    rep_valid = (code_r == 0 and ok_r and isinstance(said_rep, dict) and bool(said_rep.get("releases")))
    rep_count = len(said_rep["releases"]) if rep_valid else 0
    rep_label = "--manage vendor-feed offers the same builds for this Mac (%d of them)" % rep_count
    sec.compare("vendor-feed-report valid", rep_label, said_rep, ph,
                extra_ok=rep_valid, bless_val=tag_feed_report(said_rep))

    code_rb, said_rb, ok_rb = dumped_strict("vendor-feed-report", {"appcast": "<rss>"})
    lead_rb = "could not read %s: " % FEED_URL
    sw_rb_prefix = str((said_rb or {}).get("error") or "")[:len(lead_rb)]
    sec.compare(
        "vendor-feed-report broken",
        "or says the same way that the feed cannot be read",
        sw_rb_prefix, ph,
        extra_ok=(code_rb == 0 and ok_rb and str((said_rb or {}).get("error")).startswith(lead_rb)),
        detail=lambda ours, got: (ours, said_rb))


def check_native_vendor_signature(dumped_strict, work, book, ph):
    """The Ed25519 check itself, and the one way an archive is accepted: against the pinned key."""
    sec = book.section("check_native_vendor_signature")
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
        made = _ed25519_sign(bytes.fromhex(seed), bytes.fromhex(message))
        check("RFC 8032 test %d: this engine's arithmetic signs it as the RFC does" % (number + 1),
              made == (bytes.fromhex(public), bytes.fromhex(signature)))
        cases.append(("RFC 8032 test %d" % (number + 1), b64(bytes.fromhex(public)),
                      b64(bytes.fromhex(signature)),
                      written("rfc-%d" % number, bytes.fromhex(message)), True))
    # A key pair of this run's own, and a file longer than one read of it.
    content = bytes(range(256)) * 10000 + os.urandom(77)
    archive = written(NATIVE_ARCHIVE, content)
    public, signature = _ed25519_sign(os.urandom(32), content)
    other, _ = _ed25519_sign(os.urandom(32), b"")
    order = int.from_bytes(signature[32:], "little") + _ED25519_Q
    off_curve = next(y.to_bytes(32, "little") for y in range(2, 99)
                     if not _ed25519_isoncurve((_ed25519_xrecover(y), y)))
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
        ("the pinned key, somebody else's signature", SPARKLE_PUBKEY_B64,
         b64(signature), archive, False),
        ("a file that is not there", b64(public), b64(signature), os.path.join(folder, "missing"), False),
    ]
    differing, missing, blessed = [], [], []
    for label, key_b64, encoded, path, expected in cases:
        ref_key = "ed25519 :: %s" % label
        code, said, ok = dumped_strict("vendor-ed25519", {"key": key_b64, "signature": encoded, "path": path})
        valid_sw = (code == 0 and ok and isinstance(said, dict) and said.get("valid") is expected)
        found, ours = sec.load(ref_key, ph)
        if not found:
            if book.mode == "bless" and valid_sw:
                sec.bless(ref_key, said, ph)
                blessed.append(ref_key)
            else:
                missing.append(ref_key)
        elif not valid_sw or said != ours:
            if book.mode == "bless" and valid_sw:
                sec.bless(ref_key, said, ph)
                blessed.append(ref_key)
            else:
                differing.append((label, ours, said))
    ed_label = ("an Ed25519 signature is judged the same by this engine's arithmetic and by CryptoKit "
                "(%d cases, %d valid)" % (len(cases), sum(case[4] for case in cases)))
    if missing:
        check(ed_label, False, "missing reference key(s): " + ", ".join(missing[:3]))
    elif blessed and not differing:
        check_blessed(ed_label, blessed)
    else:
        check(ed_label, not differing, differing[:2])

    entry = {"version": "26.1120.50957", "url": NATIVE_FEED_HOST + NATIVE_ARCHIVE, "length": len(content)}
    differing, missing, blessed = [], [], []
    for label, encoded in (("no signature", ""), ("valid, but under a key made here", b64(signature)),
                           ("not a signature", "c2lnbmVk"), ("not base64", "***")):
        ref_key = "authenticate :: %s" % label
        release = dict(entry, ed_signature=encoded)
        code, said, ok = dumped_strict("vendor-authenticate", {"release": release, "archive": archive})
        refused = (code == 0 and ok and isinstance(said, dict)
                   and "died" in said and "signature" not in said)
        found, mine = sec.load(ref_key, ph)
        if not found:
            if book.mode == "bless" and refused:
                sec.bless(ref_key, said, ph)
                blessed.append(ref_key)
            else:
                missing.append(ref_key)
        elif not refused or (mine != said and not (label == "not base64" and mine is None)):
            if book.mode == "bless" and refused:
                sec.bless(ref_key, said, ph)
                blessed.append(ref_key)
            else:
                differing.append((label, mine, said))
    auth_label = ("an archive is accepted against the pinned key and no other: unsigned, or signed by "
                  "anybody else, it is refused in the same words")
    if missing:
        check(auth_label, False, "missing reference key(s): " + ", ".join(missing[:3]))
    elif blessed and not differing:
        check_blessed(auth_label, blessed)
    else:
        check(auth_label, not differing, differing[:1])


def check_native_vendor_archive(dumped_strict, work, book, ph):
    """What is taken out of an archive, and what is made of the app inside it. Returns
    an archive of a made-up Codex app for the checks that follow."""
    import zipfile
    sec = book.section("check_native_vendor_archive")
    built = os.path.join(work, "built")
    _fake_codex(os.path.join(built, "ChatGPT.app"))
    archive = _zipped(os.path.join(built, "ChatGPT.app"), os.path.join(work, "shipped", NATIVE_ARCHIVE))
    _put(os.path.join(built, "README"), "no app here\n")
    appless = os.path.join(work, "shipped", "appless.zip")
    with zipfile.ZipFile(appless, "w") as held:
        held.write(os.path.join(built, "README"), "README")
    _put(os.path.join(work, "shipped", "not.zip"), "this is not an archive")

    differing, missing, blessed, taken = [], [], [], []
    for name in (NATIVE_ARCHIVE, "appless.zip", "not.zip", "missing.zip"):
        ref_key = "extract :: %s" % name
        path = os.path.join(work, "shipped", name)
        sw_dir = os.path.join(work, "unpacked", "native", name)
        os.makedirs(sw_dir)
        code, end_sw, ok = dumped_strict("vendor-extract", {"archive": path, "workdir": sw_dir})
        valid_sw = (code == 0 and ok and isinstance(end_sw, dict))
        if isinstance(end_sw, dict):
            end_sw.pop("files", None)
        end_sw = json.loads(json.dumps(end_sw or {}).replace(sw_dir, "<workdir>"))
        sw_pair = (end_sw, sorted(_listing(sw_dir)))
        if name == NATIVE_ARCHIVE:
            taken = sw_pair[1]
        found, py_pair = sec.load(ref_key, ph)
        if not found:
            if book.mode == "bless" and valid_sw:
                sec.bless(ref_key, sw_pair, ph)
                blessed.append(ref_key)
            else:
                missing.append(ref_key)
        elif not valid_sw or py_pair != sw_pair:
            if book.mode == "bless" and valid_sw:
                sec.bless(ref_key, sw_pair, ph)
                blessed.append(ref_key)
            else:
                differing.append((name, (py_pair, sw_pair)))
    extract_ok = (len(taken) == 6 and not [name for name in taken
                                           if "extra" in name or "other" in name or "MacOS/ChatGPT" in name])
    extract_label = ("the same %d files are taken out of an archive, and the same is said of what is not one"
                     % len(taken))
    if missing:
        check(extract_label, False, "missing reference key(s): " + ", ".join(missing[:3]))
    elif blessed and not differing and extract_ok:
        check_blessed(extract_label, blessed)
    else:
        check(extract_label, not differing and extract_ok, differing[:1] or taken)

    apps = {"codex": {}, "another app": {"CFBundleIdentifier": "com.openai.chat"},
            "no version": {"CFBundleShortVersionString": None},
            "numbers": {"CFBundleVersion": 30866, "CFBundleShortVersionString": 26.5},
            "an odd identifier": {"CFBundleIdentifier": 5}}
    for name, info in apps.items():
        _fake_codex(os.path.join(work, "apps", name, "ChatGPT.app"), info)
    os.makedirs(os.path.join(work, "apps", "empty", "ChatGPT.app"))
    releases = [{"version": "26.1120.50957"}, {"version": "9.9"}, {"version": "(local archive)"},
                {"version": ""}]
    differing, missing, blessed = [], [], []
    for name in list(apps) + ["empty"]:
        for release in releases:
            ref_key = "source-app :: %s :: %s" % (name, release["version"])
            app = os.path.join(work, "apps", name, "ChatGPT.app")
            code, said, ok = dumped_strict("vendor-source-app", {"app": app, "release": release})
            valid_sw = (code == 0 and ok and isinstance(said, dict))
            found, mine = sec.load(ref_key, ph)
            if not found:
                if book.mode == "bless" and valid_sw:
                    sec.bless(ref_key, said, ph)
                    blessed.append(ref_key)
                else:
                    missing.append(ref_key)
            elif not valid_sw or mine != said:
                if book.mode == "bless" and valid_sw:
                    sec.bless(ref_key, said, ph)
                    blessed.append(ref_key)
                else:
                    differing.append((name, release, mine, said))
    src_label = ("the app in an archive must be Codex, in the version the feed promised: the same ones "
                 "pass and the same are refused (%d cases)" % (len(releases) * (len(apps) + 1)))
    if missing:
        check(src_label, False, "missing reference key(s): " + ", ".join(missing[:3]))
    elif blessed and not differing:
        check_blessed(src_label, blessed)
    else:
        check(src_label, not differing, differing[:1])

    def staged(end):
        """An end with the folder it worked in, which is named by chance, taken out."""
        text = json.dumps(end or {})
        folders = set(re.findall(r"fetch-vendor-[A-Za-z0-9_]+", text))
        end = json.loads(re.sub(r"fetch-vendor-[A-Za-z0-9_]+", "fetch-vendor-X", text))
        end.pop("workdir", None)
        return end, [name for name in folders if os.path.exists(os.path.join(tempfile.gettempdir(), name))]

    release = {"version": "26.1120.50957", "url": NATIVE_FEED_HOST + NATIVE_ARCHIVE}
    destination = os.path.join(work, "staged")
    code, raw_sw_staged, ok = dumped_strict("vendor-staged", {"archive": archive, "release": release})
    said, left_there = staged(raw_sw_staged)
    staged_extra = (code == 0 and ok and isinstance(said, dict)
                    and said.get("died", "").startswith("fetch-vendor: code signature verification failed:\n  - ")
                    and said.get("died", "").count("\n  - ") == 4
                    and not os.path.exists(destination) and not left_there)
    sec.compare(
        "stage_and_install unsigned",
        "an unpacked app whose pieces are not signed by OpenAI is refused by both before anything "
        "is copied, and the folder it was unpacked in is gone",
        said, ph,
        extra_ok=staged_extra,
        detail=lambda ours, got: (ours, got, left_there))
    return archive


def check_native_vendor_pipeline(run, dumped_strict, work, archive, book, ph):
    """From a feed entry to the signature check, where it ends for anything that is not OpenAI's."""
    sec = book.section("check_native_vendor_pipeline")
    content = _read(archive)
    _, signature = _ed25519_sign(os.urandom(32), content)
    address = "file://" + archive

    def feed(encoded):
        return ('<rss xmlns:sparkle="%s"><channel><item><title>26.1120.50957</title>'
                '<sparkle:version>30866</sparkle:version><pubDate>Fri, 20 Nov 2026 18:22:11 +0000</pubDate>'
                '<sparkle:hardwareRequirements>arm64</sparkle:hardwareRequirements>'
                '<enclosure url="%s" length="%d" %s/></item></channel></rss>'
                % (SPARKLE_NS, address, len(content),
                   'sparkle:edSignature="%s"' % encoded if encoded is not None else ""))

    def fetched_one(encoded, *more):
        dest, kept = os.path.join(work, "fetched", "native"), os.path.join(work, "downloads", "native")
        argv = ["--arch", "arm64", "--dest", dest, "--archive-dir", kept] + list(more)
        code, end, ok_j = dumped_strict("vendor-feed", {"argv": argv, "appcast": feed(encoded)})
        ok = (code == 0 and ok_j and isinstance(end, dict))
        text = json.dumps(end or {}).replace(dest, "<dest>").replace(kept, "<archives>")
        return (json.loads(text), _listing(dest), sorted(os.listdir(kept))), ok

    valid = base64.b64encode(signature).decode("ascii")
    first_sw, first_ok = fetched_one(valid)
    sec.compare(
        "first fetch (invalid key)",
        "a download whose signature is not OpenAI's ends at the signature for both: the archive "
        "is kept, nothing is unpacked or installed",
        first_sw, ph,
        extra_ok=(first_ok and "Ed25519 verification FAILED" in first_sw[0].get("died", "")
                  and first_sw[1] == {} and first_sw[2] == [NATIVE_ARCHIVE]
                  and "downloaded 0 MB to <archives>/%s" % NATIVE_ARCHIVE in first_sw[0]["log"]
                  and first_sw[0]["log"][-1] == "verifying Ed25519 signature"))

    again_sw, again_ok = fetched_one(valid)
    sec.compare(
        "second fetch (reused archive)",
        "an archive already downloaded is used again by both, and checked again",
        again_sw, ph,
        extra_ok=(again_ok and "reusing <archives>/%s" % NATIVE_ARCHIVE in again_sw[0]["log"]
                  and again_sw[0]["died"] == first_sw[0]["died"]))

    bare_sw, bare_ok = fetched_one("")
    absent_sw, absent_ok = fetched_one(None)
    short_sw, short_ok = fetched_one("c2lnbmVk")
    sig_inv = (bare_ok and absent_ok and short_ok
               and "carries no edSignature" in bare_sw[0]["died"]
               and bare_sw[0]["died"] == absent_sw[0]["died"]
               and "Ed25519 verification FAILED" in short_sw[0]["died"] and bare_sw[1] == {})
    sig_label = "an entry with no signature, or with one that is none, gets no further with either"
    sig_items = (("empty signature", bare_sw), ("absent signature", absent_sw),
                 ("short signature", short_sw))
    miss_s, diff_s, bless_s = [], [], []
    for k, sw_v in sig_items:
        f_k, py_v = sec.load(k, ph)
        if not f_k:
            if book.mode == "bless" and sig_inv:
                sec.bless(k, sw_v, ph)
                bless_s.append(k)
            else:
                miss_s.append(k)
        elif py_v != sw_v:
            if book.mode == "bless" and sig_inv:
                sec.bless(k, sw_v, ph)
                bless_s.append(k)
            else:
                diff_s.append((k, py_v, sw_v))
    if miss_s:
        check(sig_label, False, "missing reference key(s): " + ", ".join(miss_s))
    elif bless_s and not diff_s and sig_inv:
        check_blessed(sig_label, bless_s)
    else:
        check(sig_label, not diff_s and sig_inv, diff_s[:1] or (bare_sw, absent_sw, short_sw))

    _fake_tree(os.path.join(work, "fetched", "native"), "mine")
    held_sw, held_ok = fetched_one(valid)
    forced_sw, forced_ok = fetched_one(valid, "--force")
    force_inv = (held_ok and forced_ok
                 and held_sw[0]["died"] == "fetch-vendor: <dest>/Codex Computer Use.app already exists; "
                                           "pass --force to replace it"
                 and not [line for line in held_sw[0]["log"] if line.startswith("hashing")]
                 and "Ed25519 verification FAILED" in forced_sw[0]["died"]
                 and forced_sw[1] == held_sw[1] and "mark" in forced_sw[1]
                 and not os.path.exists(os.path.join(work, "fetched", "native.previous")))
    force_label = "a runtime that is there is replaced only with --force, and survives a download that is refused"
    force_items = (("existing runtime without --force", held_sw),
                   ("existing runtime with --force", forced_sw))
    miss_f, diff_f, bless_f = [], [], []
    for k, sw_v in force_items:
        f_k, py_v = sec.load(k, ph)
        if not f_k:
            if book.mode == "bless" and force_inv:
                sec.bless(k, sw_v, ph)
                bless_f.append(k)
            else:
                miss_f.append(k)
        elif py_v != sw_v:
            if book.mode == "bless" and force_inv:
                sec.bless(k, sw_v, ph)
                bless_f.append(k)
            else:
                diff_f.append((k, py_v, sw_v))
    if miss_f:
        check(force_label, False, "missing reference key(s): " + ", ".join(miss_f))
    elif bless_f and not diff_f and force_inv:
        check_blessed(force_label, bless_f)
    else:
        check(force_label, not diff_f and force_inv, diff_f[:1] or (held_sw, forced_sw))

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


def check_native_vendor_download(dumped_strict, work, archive, book, ph):
    """Downloads: from a file, and from a server on this machine that honours a range
    or does not. Nothing is pointed at any other host."""
    sec = book.section("check_native_vendor_download")
    content = _read(archive)
    size = len(content)
    ph_dl = ph.extend(bytes_values={
        "ARCHIVE_BYTES": content,
        "ARCHIVE_BYTES_PLUS_MORE": content + b"more",
    })

    def fetched_one(address, name, expected=0, resume=False, part=None):
        destination = os.path.join(work, "got", "native", name)
        os.makedirs(os.path.dirname(destination), exist_ok=True)
        if part is not None:
            with open(destination + ".part", "wb") as fh:
                fh.write(part)
        code, end, ok_j = dumped_strict("vendor-download", {"url": address, "destination": destination,
                                                            "expected": expected, "resume": resume})
        ok = (code == 0 and ok_j and isinstance(end, dict))
        end = json.loads(json.dumps(end or {}).replace(os.path.dirname(destination), "<folder>"))
        return (end, _read(destination), _read(destination + ".part")), ok

    def landed_ok(end_tuple, landed=True):
        return (end_tuple[1] == content) is landed

    local = "file://" + archive
    whole_sw, whole_ok = fetched_one(local, "whole.zip", size)
    sec.compare(
        "file: whole",
        "a download from a file lands whole for both, by way of a .part, and says the same",
        whole_sw, ph_dl,
        extra_ok=(whole_ok and landed_ok(whole_sw, True) and whole_sw[2] is None
                  and whole_sw[0] == {"size": size, "log": ["downloading whole.zip (0 MB)",
                                                            "downloaded 0 MB to <folder>/whole.zip"]}))

    short_sw, short_ok = fetched_one(local, "short.zip", size + 1)
    sec.compare(
        "file: short",
        "one that is not the size the feed declared is refused by both, and stays a .part",
        short_sw, ph_dl,
        extra_ok=(short_ok and landed_ok(short_sw, False) and short_sw[2] == content
                  and "size mismatch: got %d bytes, the feed declared %d." % (size, size + 1)
                  in short_sw[0].get("died", "")
                  and "The download looks truncated; try again." in short_sw[0].get("died", "")
                  and "--resume" not in short_sw[0].get("died", "")))

    again_sw, again_ok = fetched_one(local, "again.zip", size, resume=True, part=b"left over")
    sec.compare(
        "file: again",
        "a resume the other end does not honour starts over for both",
        again_sw, ph_dl,
        extra_ok=(again_ok and landed_ok(again_sw, True) and again_sw[0].get("log", [])[:2] == [
            "resuming at 0 MB", "server ignored the range request; restarting the download"]))

    gone_sw, gone_ok = fetched_one("file://" + archive + ".nothing", "gone.zip")
    lead, tail = "fetch-vendor: download failed: ", "\n  url: file://%s.nothing" % archive
    gone_sw_shape = (gone_sw[0].get("died", "").startswith(lead),
                     gone_sw[0].get("died", "").endswith(tail), gone_sw[1], gone_sw[2])
    sec.compare(
        "file: gone",
        "a download that cannot start says so, with the address (the reason is the system's own)",
        gone_sw_shape, ph_dl,
        extra_ok=(gone_ok and gone_sw_shape == (True, True, None, None)),
        detail=lambda ours, got: (ours, gone_sw))

    try:
        server, address = _range_server(content)
    except OSError as exc:
        print("      (no server can listen on this machine: %s; downloads over HTTP are not compared)" % exc)
        return
    ph_http = ph_dl.extend(strings=[("http://127.0.0.1:{{PORT}}", address)])
    try:
        half = content[:size // 2]
        plain_sw, plain_ok = fetched_one(address + "/whole", "http.zip", size)
        resumed_sw, resumed_ok = fetched_one(address + "/range", "resumed.zip", size,
                                             resume=True, part=half)
        ignored_sw, ignored_ok = fetched_one(address + "/whole", "ignored.zip", size,
                                             resume=True, part=half)
        unsized_sw, unsized_ok = fetched_one(address + "/unsized", "unsized.zip", size)
        missing_sw, missing_ok = fetched_one(address + "/gone", "missing.zip", size)
        beyond_sw, beyond_ok = fetched_one(address + "/range", "beyond.zip", size,
                                           resume=True, part=content + b"more")

        def compare_pair(label, items, invariant_ok):
            miss, diff, blessed = [], [], []
            for k, sw_v in items:
                f_k, py_v = sec.load(k, ph_http)
                if not f_k:
                    if book.mode == "bless" and invariant_ok:
                        sec.bless(k, sw_v, ph_http)
                        blessed.append(k)
                    else:
                        miss.append(k)
                elif py_v != sw_v:
                    if book.mode == "bless" and invariant_ok:
                        sec.bless(k, sw_v, ph_http)
                        blessed.append(k)
                    else:
                        diff.append((k, py_v, sw_v))
            if miss:
                check(label, False, "missing reference key(s): " + ", ".join(miss))
            elif blessed and not diff and invariant_ok:
                check_blessed(label, blessed)
            else:
                check(label, not diff and invariant_ok, diff[:1] or [sw for _, sw in items])

        compare_pair(
            "over HTTP both land the same file and say the same, with the length given or not",
            [("http: plain", plain_sw), ("http: unsized", unsized_sw)],
            plain_ok and unsized_ok and landed_ok(plain_sw, True) and landed_ok(unsized_sw, True)
            and plain_sw[0].get("log") == ["downloading http.zip (0 MB)",
                                           "downloaded 0 MB to <folder>/http.zip"])

        compare_pair(
            "a resume the server honours continues the .part for both, and one it ignores starts over",
            [("http: resumed", resumed_sw), ("http: ignored", ignored_sw)],
            resumed_ok and ignored_ok and landed_ok(resumed_sw, True) and landed_ok(ignored_sw, True)
            and resumed_sw[0].get("log", [""])[0] == "resuming at 0 MB"
            and "server ignored the range request; restarting the download" not in resumed_sw[0].get("log", [])
            and "server ignored the range request; restarting the download" in ignored_sw[0].get("log", []))

        compare_pair(
            "a refusal by the server, and a .part longer than the file, end the same way for both",
            [("http: missing", missing_sw), ("http: beyond", beyond_sw)],
            missing_ok and beyond_ok and landed_ok(missing_sw, False) and landed_ok(beyond_sw, False)
            and missing_sw[0].get("died") == "fetch-vendor: download failed: HTTP 404 for %s/gone" % address
            and "size mismatch" in beyond_sw[0].get("died", ""))

        agents = set(agent for _, _, agent in server.asked)
        ranges = sorted(set(asked for path, asked, _ in server.asked if path == "/range"))
        expected_ranges = ["bytes=%d-" % (size // 2), "bytes=%d-" % (size + 4)]
        sec.compare(
            "http: user_agent",
            "both ask as the same client, and for the same range",
            agents, ph_http,
            extra_ok=(agents == {VENDOR_USER_AGENT} and ranges == expected_ranges),
            detail=lambda _ours, _got: (agents, ranges))
    finally:
        server.shutdown()
        server.server_close()


def check_native_vendor_trees(native, run, dumped, dumped_strict, work, book, ph):
    """Code signatures, and a tree put in place: --install-vendor and --restore-vendor
    on scratch folders from a made-up Codex app."""
    sec = book.section("check_native_vendor_trees")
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
    asked = [(name, {"tree": os.path.join(trees, name)})
             for name in ("unsigned", "partial", "empty", "signed", "nowhere")]
    asked.append(("ChatGPT.app", {"app": os.path.join(work, "built", "ChatGPT.app")}))
    differing, missing, blessed, sw_verify = [], [], [], {}
    for name, target in asked:
        ref_key = "verify :: %s" % name
        code, said, ok_j = dumped_strict("vendor-verify", target)
        valid_sw = (code == 0 and ok_j and isinstance(said, dict) and said.get("ok") is False)
        sw_verify[name] = said
        found, ours = sec.load(ref_key, ph)
        if not found:
            if book.mode == "bless" and valid_sw:
                sec.bless(ref_key, said, ph)
                blessed.append(ref_key)
            else:
                missing.append(ref_key)
        elif not valid_sw or said != ours:
            if book.mode == "bless" and valid_sw:
                sec.bless(ref_key, said, ph)
                blessed.append(ref_key)
            else:
                differing.append((target, ours, said))
    verify_label = ("code signatures are judged the same, piece by piece: unsigned, missing, not executable "
                    "(%d trees)" % len(asked))
    if missing:
        check(verify_label, False, "missing reference key(s): " + ", ".join(missing[:3]))
    elif blessed and not differing:
        check_blessed(verify_label, blessed)
    else:
        check(verify_label, not differing, differing[:1])
    if adhoc == [0, 0]:
        report = (sw_verify.get("signed") or {}).get("report") or {}
        check("a piece with a valid signature that is not OpenAI's team's is refused by both, for its team",
              "bin/node: TeamIdentifier is 'not set', expected '2DC432GLL2'" in (report.get("errors") or [])
              and "bin/node_repl: TeamIdentifier is 'not set', expected '2DC432GLL2'" in (report.get("errors") or [])
              and not report.get("components"), report)
    else:
        print("      (codesign cannot sign here; a piece signed by somebody else is not compared)")

    native_entry = (dumped("vendor-constants")[1] or {}).get("entry") or shlex.quote(native)

    def run_cmd(*argv, name="tree", app=None):
        dest = os.path.join(work, "placed", "native", name)
        given = [arg.replace("<dest>", dest) for arg in argv]
        said = run(*given, env=dict(os.environ, CODEX_APP_PATH=app or os.environ["CODEX_APP_PATH"]))
        words = [text.decode("utf-8", "replace").replace(dest, "<dest>")
                 .replace(native_entry, "<entry>") for text in (said.stdout, said.stderr)]
        return (said.returncode, words[0], words[1], _listing(dest), _listing(dest + ".previous"))

    def seed(mark, name="tree", suffix="", node=True):
        _fake_tree(os.path.join(work, "placed", "native", name) + suffix, mark, node=node)

    lacking = os.path.join(work, "lacking", "ChatGPT.app")
    _fake_codex(lacking, node=False)
    cmd_plan = [
        ("nothing is kept yet", ("--restore-vendor", "<dest>"), "tree", None, None),
        ("a first copy", ("--install-vendor", "<dest>"), "tree", None, None),
        ("a second, not forced", ("--install-vendor", "<dest>"), "tree", None,
         lambda: (seed("in use"), seed("kept good", suffix=".previous"))),
        ("a second, forced", ("--install-vendor", "<dest>", "--force"), "tree", None, None),
        ("restore with unsigned previous", ("--restore-vendor", "<dest>"), "tree", None, None),
        ("restore with = syntax", ("--restore-vendor=<dest>",), "tree", None, None),
        ("forced without previous", ("--install-vendor", "<dest>", "--force"), "solo", None,
         lambda: seed("solo", name="solo")),
        ("restore with incomplete previous", ("--restore-vendor", "<dest>"), "halfprev", None,
         lambda: (seed("active", name="halfprev"),
                  seed("broken-prev", name="halfprev", suffix=".previous", node=False))),
        ("a path spelled the long way", ("--install-vendor", "<dest>/./x/../", "--force"), "other", None, None),
        ("a source without node", ("--install-vendor", "<dest>"), "none", lacking, None),
    ]
    differing, missing, blessed, said_map = [], [], [], {}
    for label, argv, name, app, setup_fn in cmd_plan:
        if setup_fn:
            setup_fn()
        ref_key = "command :: %s" % label
        sw_end = run_cmd(*argv, name=name, app=app)
        said_map[label] = sw_end
        found, py_end = sec.load(ref_key, ph)
        if not found:
            if book.mode == "bless":
                sec.bless(ref_key, sw_end, ph)
                blessed.append(ref_key)
            else:
                missing.append(ref_key)
        elif py_end != sw_end:
            if book.mode == "bless":
                sec.bless(ref_key, sw_end, ph)
                blessed.append(ref_key)
            else:
                differing.append((label, (py_end, sw_end)))
    cmd_label = ("--install-vendor and --restore-vendor say the same, exit the same and leave the same files "
                 "(%d steps)" % len(cmd_plan))
    if missing:
        check(cmd_label, False, "missing reference key(s): " + ", ".join(missing[:3]))
    elif blessed and not differing:
        check_blessed(cmd_label, blessed)
    else:
        check(cmd_label, not differing, differing[:1])
    check("with nothing kept there is nothing to restore; a failed first copy leaves nothing behind",
          said_map["nothing is kept yet"][:2] == (1, "no previous runtime is kept at <dest>.previous\n")
          and said_map["a first copy"][0] == 1
          and said_map["a first copy"][1].startswith(
              "staged copy for <dest> failed verification: Codex Computer Use.app: ")
          and said_map["a first copy"][3:] == ({}, {})
          and said_map["a first copy"][2].split("\n")[:4] == [
              "[codex-computer-use] installing from the installed Codex app",
              "[codex-computer-use] copied Codex Computer Use.app",
              "[codex-computer-use] copied bin/node_repl",
              "[codex-computer-use] copied bin/node"], said_map["a first copy"][:3])
    check("a runtime that is there is copied over only with --force",
          said_map["a second, not forced"][:3] == (
              1, "<dest>/Codex Computer Use.app already exists; pass --force to replace it\n", ""),
          said_map["a second, not forced"][:3])
    forced = said_map["a second, forced"]
    solo = said_map["forced without previous"]
    back, again = said_map["restore with unsigned previous"], said_map["restore with = syntax"]
    halfprev = said_map["restore with incomplete previous"]
    check("a forced copy that fails verification leaves both the runtime in use and .previous untouched",
          forced[0] == 1 and forced[1].startswith("staged copy for <dest> failed verification: ")
          and forced[3] == said_map["a second, not forced"][3]
          and forced[4] == said_map["a second, not forced"][4]
          and "[codex-computer-use] kept the replaced runtime as <dest>.previous" not in forced[2]
          and solo[0] == 1 and solo[3] and solo[4] == {},
          (forced[:3], solo[:3], solo[4]))
    check("restore refuses an unverified or incomplete .previous without swapping",
          back[0] == 1 and back[1].startswith("previous runtime at <dest>.previous failed verification: ")
          and back[3] == forced[3] and back[4] == forced[4] and again == back
          and halfprev[:2] == (1, "no previous runtime is kept at <dest>.previous\n")
          and "mark" in halfprev[3], (back[:3], halfprev[:3]))
    check("and without a whole source nothing is copied",
          said_map["a source without node"][:3] == (
              1, "no usable runtime to copy from (missing: node).\n  Install the Codex desktop app, "
                 "or download one: <entry> --fetch-vendor\n", "")
          and said_map["a source without node"][3:] == ({}, {}), said_map["a source without node"])
    left = sorted(os.listdir(os.path.join(work, "placed", "native")))
    sec.compare(
        "placed directory entries",
        "only complete or seeded trees stay: nothing staged, parked, or half copied",
        left, ph,
        extra_ok=(left == ["halfprev", "halfprev.previous", "solo", "tree", "tree.previous"]))

    # Direct tree operations (mid-copy failures, incomplete trees, atomic swaps).
    src_good = os.path.join(trees, "op-source")
    _fake_tree(src_good, "src-good")
    src_mid = os.path.join(trees, "op-mid")
    _fake_tree(src_mid, "src-mid")
    os.chmod(os.path.join(src_mid, "bin", "node"), 0o000)

    def one_op(case, op, setup, service="", bin_dir=""):
        folder = os.path.join(work, "tree-ops", "native", case)
        os.makedirs(folder, exist_ok=True)
        dest = os.path.join(folder, "macos")
        setup(dest)
        code, res, ok_j = dumped_strict("vendor-tree-op", {"op": op, "destination": dest,
                                                           "service": service, "bin": bin_dir})
        ok_op = (code == 0 and ok_j and isinstance(res, dict))
        text = json.dumps(res).replace(dest, "<dest>")
        return (json.loads(text), sorted(os.listdir(folder)),
                _listing(dest), _listing(dest + ".previous")), ok_op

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
    op_diff, op_missing, op_blessed, op_sw = [], [], [], {}
    try:
        for name, op, setup, svc, bd in op_cases:
            ref_key = "tree-op :: %s" % name
            sw_res, sw_ok = one_op(name, op, setup, svc, bd)
            op_sw[name] = sw_res
            found, py_res = sec.load(ref_key, ph)
            if not found:
                if book.mode == "bless" and sw_ok:
                    sec.bless(ref_key, sw_res, ph)
                    op_blessed.append(ref_key)
                else:
                    op_missing.append(ref_key)
            elif not sw_ok or py_res != sw_res:
                if book.mode == "bless" and sw_ok:
                    sec.bless(ref_key, sw_res, ph)
                    op_blessed.append(ref_key)
                else:
                    op_diff.append((name, (py_res, sw_res)))
    finally:
        os.chmod(os.path.join(src_mid, "bin", "node"), 0o755)
    op_label = ("staged install, mid-copy failure and incomplete-tree handling match across both engines (%d cases)"
                % len(op_cases))
    if op_missing:
        check(op_label, False, "missing reference key(s): " + ", ".join(op_missing[:3]))
    elif op_blessed and not op_diff:
        check_blessed(op_label, op_blessed)
    else:
        check(op_label, not op_diff, op_diff[:1])
    mid_first = op_sw["midcopy-fail-first"]
    mid_rep = op_sw["midcopy-fail-replace"]
    over_inc = op_sw["install-over-incomplete"]
    rest_over = op_sw["restore-over-incomplete"]

    def mark_of(case, suffix=""):
        return _read(os.path.join(work, "tree-ops", "native", case, "macos" + suffix, "mark"))

    check("mid-copy failures leave no half tree and never disturb the runtime in use or .previous",
          "died" in mid_first[0] and mid_first[1] == []
          and "died" in mid_rep[0] and mid_rep[1] == ["macos", "macos.previous"]
          and mark_of("midcopy-fail-replace") == b"v1"
          and mark_of("midcopy-fail-replace", ".previous") == b"v0"
          and over_inc[1] == ["macos", "macos.previous"]
          and mark_of("install-over-incomplete", ".previous") == b"v0"
          and rest_over[0].get("restored") is True and rest_over[1] == ["macos"],
          (mid_first[:2], mid_rep[:2], over_inc[:2], rest_over[:2]))
    check("interrupted .swap and .previous.old are recovered when their home is empty and complete, else removed",
          op_sw["recover-swap-install"][1] == ["macos", "macos.previous"]
          and mark_of("recover-swap-install", ".previous") == b"v1"
          and op_sw["recover-swap-install-fail"][1] == ["macos"]
          and mark_of("recover-swap-install-fail") == b"v1"
          and op_sw["recover-swap-restore-with-prev"][0].get("restored") is True
          and mark_of("recover-swap-restore-with-prev") == b"v0"
          and mark_of("recover-swap-restore-with-prev", ".previous") == b"v1"
          and op_sw["recover-swap-restore-no-prev"][0].get("restored") is False
          and op_sw["recover-swap-restore-no-prev"][1] == ["macos"]
          and mark_of("recover-swap-restore-no-prev") == b"v1"
          and op_sw["recover-swap-set-aside"][1] == ["macos.previous"]
          and mark_of("recover-swap-set-aside", ".previous") == b"v1"
          and op_sw["discard-incomplete-swap-install"][1] == ["macos"]
          and op_sw["discard-incomplete-swap-restore"][1] == []
          and op_sw["discard-swap-when-dest-present"][1] == ["macos", "macos.previous"]
          and mark_of("discard-swap-when-dest-present", ".previous") == b"v2"
          and op_sw["recover-prev-old-restore"][0].get("restored") is True
          and mark_of("recover-prev-old-restore") == b"v0"
          and mark_of("recover-prev-old-restore", ".previous") == b"v2"
          and op_sw["recover-prev-old-install-over-half"][1] == ["macos", "macos.previous"]
          and mark_of("recover-prev-old-install-over-half", ".previous") == b"v0"
          and mark_of("discard-prev-old-when-prev-present") == b"v1"
          and op_sw["discard-prev-old-when-prev-present"][1] == ["macos", "macos.previous"]
          and op_sw["discard-incomplete-prev-old-restore"][0].get("restored") is False
          and op_sw["discard-incomplete-prev-old-restore"][1] == ["macos"]
          and op_sw["recover-both-swap-and-prev-old"][0].get("restored") is True
          and mark_of("recover-both-swap-and-prev-old") == b"v0"
          and mark_of("recover-both-swap-and-prev-old", ".previous") == b"v1",
          {k: v[1] for k, v in op_sw.items() if k.startswith(("recover-", "discard-"))})

    # PATH poisoning check: codesign, unzip and ditto are never invoked via PATH.
    poison = os.path.join(work, "poison-bin")
    sentinel = os.path.join(work, "poison-hit.log")
    for tool in ("codesign", "unzip", "ditto"):
        _put(os.path.join(poison, tool), "#!/bin/sh\necho %s >> '%s'\nexit 0\n" % (tool, sentinel), 0o755)
    poison_env = dict(os.environ, PATH=poison + os.pathsep + os.environ.get("PATH", ""))
    dumped("vendor-verify", {"tree": os.path.join(trees, "unsigned")}, env=poison_env)
    dumped("vendor-tree-op", {"op": "install", "destination": os.path.join(work, "path-sw"),
                              "service": os.path.join(src_good, "Codex Computer Use.app"),
                              "bin": os.path.join(src_good, "bin")}, env=poison_env)
    os.makedirs(os.path.join(work, "path-u-sw"), exist_ok=True)
    dumped("vendor-extract", {"archive": os.path.join(work, "shipped", "not.zip"),
                              "workdir": os.path.join(work, "path-u-sw")}, env=poison_env)
    sw_poison_ok = (not os.path.exists(sentinel) and _tree_complete(os.path.join(work, "path-sw")))
    sec.compare(
        "path poisoning",
        "neither engine runs codesign, unzip or ditto through PATH",
        sw_poison_ok, ph,
        extra_ok=sw_poison_ok, detail=lambda _ours, _got: _read(sentinel))


def check_native_vendor_report(native, run, dumped, dumped_strict, work, book, ph, home_tree):
    """What --vendor prints and what the management app is told, in a HOME with no
    runtime, with one, and with one kept beside it."""
    sec = book.section("check_native_vendor_report")
    native_entry = (dumped("vendor-constants")[1] or {}).get("entry") or shlex.quote(native)

    def tag_report(val):
        if isinstance(val, dict) and val.get("arch") == ph.values["HOST_ARCH"]:
            return dict(val, arch=_PlaceholderTag("HOST_ARCH"))
        return val

    def table_one():
        said = run("--vendor")
        return (said.returncode, said.stdout.decode("utf-8").replace(native_entry, "<entry>"))

    def report_one():
        code, val, ok_j = dumped_strict("vendor-report")
        return val, (code == 0 and ok_j and isinstance(val, dict))

    def origin_one(destination):
        code, val, ok_j = dumped_strict("vendor-origin", {"destination": destination})
        return val, (code == 0 and ok_j and isinstance(val, dict))

    def provenance_one(text):
        _put(os.path.join(work, "provenance", "provenance.json"), text)
        # Strict JSON parse: distinguish legitimate `null` from a crash or empty stdout.
        code, val, ok_j = dumped_strict("vendor-provenance-read", {"tree": os.path.join(work, "provenance")})
        return val, (code == 0 and ok_j)

    states = ["no runtime", "part of one", "one in use and one kept"]
    sw_tables = []
    sw_reports, sw_rep_ok = [], True
    sw_origins, sw_orig_ok = [], True
    origin_tags = [
        "00 home_tree (no runtime)", "01 ~/elsewhere (no runtime)",
        "02 work/x/../y (part of one)",
        "03 home_tree (complete)", "04 work/elsewhere (complete)",
        "05 ~/.codex-computer-use/vendor/macos/ (complete)",
    ]

    def snap_table():
        sw_tables.append(table_one())

    def snap_report():
        nonlocal sw_rep_ok
        val, ok_r = report_one()
        sw_rep_ok = sw_rep_ok and ok_r
        sw_reports.append(val)

    def snap_origin(destination):
        nonlocal sw_orig_ok
        val, ok_o = origin_one(destination)
        sw_orig_ok = sw_orig_ok and ok_o
        sw_origins.append(val)

    snap_table()
    snap_report()
    snap_origin(home_tree)
    snap_origin("~/elsewhere")
    _fake_tree(home_tree, "in use", node=False)
    snap_table()
    snap_report()
    snap_origin(os.path.join(work, "x", "..", "y"))
    _put(os.path.join(home_tree, "bin", "node"), "#!/bin/sh\n", 0o755)
    _put(os.path.join(home_tree, "provenance.json"), json.dumps({
        "feed": {"version": VERIFIED_LATEST_VERSION,
                 "release_date": "Fri, 20 Nov 2026"},
        "origin": {"kind": "archive"}, "signature": {"checked": True},
        "fetched_at": "2026-11-27T10:00:00Z"}))
    _fake_tree(home_tree + ".previous", "kept", node=False)
    half_prev_sw, half_prev_ok = report_one()
    _put(os.path.join(home_tree + ".previous", "bin", "node"), "#!/bin/sh\n", 0o755)
    snap_table()
    snap_report()
    snap_origin(home_tree)
    snap_origin(os.path.join(work, "elsewhere"))
    snap_origin("~/.codex-computer-use/vendor/macos/")

    def compare_multi(check_label, items, invariant_ok, detail_fallback=None):
        miss, diff, blessed = [], [], []
        for k, sw_v, bless_v in items:
            f_k, want_v = sec.load(k, ph)
            if not f_k:
                if book.mode == "bless" and invariant_ok:
                    sec.bless(k, bless_v, ph)
                    blessed.append(k)
                else:
                    miss.append(k)
            elif want_v != sw_v:
                if book.mode == "bless" and invariant_ok:
                    sec.bless(k, bless_v, ph)
                    blessed.append(k)
                else:
                    diff.append((k, want_v, sw_v))
        if miss:
            check(check_label, False, "missing reference key(s): " + ", ".join(miss[:3]))
        elif blessed and not diff and invariant_ok:
            check_blessed(check_label, blessed)
        else:
            check(check_label, not diff and invariant_ok, diff[:1] or detail_fallback)

    table_inv = (all(t[0] == 0 for t in sw_tables)
                 and sw_tables[0][1].startswith("resolved: (none)\n")
                 and "<entry> --fetch-vendor" in sw_tables[0][1]
                 and sw_tables[1][1].startswith("resolved: (none)\n")
                 and "<entry> --fetch-vendor" in sw_tables[1][1]
                 and sw_tables[2][1].startswith("resolved: %s\n" % home_tree) and "<-" in sw_tables[2][1])
    compare_multi(
        "--vendor prints the same with %s" % ", with ".join(states),
        [("--vendor :: %s" % st, sw_tables[i], sw_tables[i]) for i, st in enumerate(states)],
        table_inv, sw_tables[1])

    rep_inv = (sw_rep_ok and half_prev_ok and all(bool(r) for r in sw_reports)
               and (half_prev_sw or {}).get("previous") is None
               and sw_reports[0]["inUse"] is None and sw_reports[0]["copySource"] == "the installed Codex app"
               and sw_reports[1]["inUse"] is None
               and sw_reports[2]["previous"]["path"] == home_tree + ".previous"
               and sw_reports[2]["provenance"]["verified"] is True
               and sw_reports[2]["service"]["version"] == "1.2.3")
    rep_items = [
        ("--manage vendor :: %s" % st, sw_reports[i], tag_report(sw_reports[i]))
        for i, st in enumerate(states)
    ] + [("--manage vendor :: half previous", half_prev_sw, tag_report(half_prev_sw))]
    compare_multi(
        "--manage vendor tells the management app the same in each: in use, kept, copy source",
        rep_items, rep_inv, (half_prev_sw, sw_reports[2]))

    orig_inv = (sw_orig_ok
                and sw_origins[0]["origin"] == "the installed Codex app"
                and sw_origins[2]["origin"] == "the installed Codex app"
                and sw_origins[-2]["origin"] == home_tree
                and sw_origins[-1]["origin"] == "the installed Codex app")
    compare_multi(
        "a copy would come from the same place for both: the Codex app, or the tree in use (%d cases)"
        % len(sw_origins),
        [("origin :: %s" % origin_tags[i], sw_origins[i], sw_origins[i])
         for i in range(len(sw_origins))],
        orig_inv, sw_origins)

    records = ['{"feed": {"version": "%s", "release_date": "d", "verified_pin": false}, "origin": '
               '{"kind": "archive"}, "signature": {"checked": true}, "fetched_at": "t"}'
               % VERIFIED_LATEST_VERSION,
               '{"feed": {"version": "0.0.1", "verified_pin": true}}', "{}", "[]", '"text"', "{not json",
               '{"feed": "text"}', '{"feed": null, "origin": []}', '{"origin": [1]}', '{"signature": 5}',
               '{"signature": {"checked": "yes"}}', '{"signature": {"checked": 0}}',
               '{"feed": {"version": 5}, "fetched_at": 7, "origin": {"kind": ["a"]}}', ""]
    sw_held, sw_held_ok = [], True
    for text in records:
        v_sw, ok_sw = provenance_one(text)
        sw_held.append(v_sw)
        sw_held_ok = sw_held_ok and ok_sw
    code_abs, absent_sw, ok_abs = dumped_strict("vendor-provenance-read",
                                                {"tree": os.path.join(work, "no such tree")})
    prov_inv = (sw_held_ok and code_abs == 0 and ok_abs
                and isinstance(sw_held[0], dict) and sw_held[0].get("verified") is True
                and isinstance(sw_held[1], dict) and sw_held[1].get("verified") is False
                and absent_sw is None)
    compare_multi(
        "a tree's provenance.json is read the same, and the same ones are no record (%d, %d none)"
        % (len(sw_held), sw_held.count(None)),
        [("provenance-read", sw_held, sw_held),
         ("provenance-read absent", absent_sw, absent_sw)],
        prov_inv, (sw_held, absent_sw))

    asked = {"origin": {"kind": "archive", "path": "/tmp/café/a.zip", "url": NATIVE_FEED_HOST + "a.zip"},
             "app": {"bundle_id": "com.openai.codex", "version": "26.1120.50957", "build": "30866"},
             "release": {"version": "26.1120.50957", "date": "Fri, 20 Nov 2026 18:22:11 +0000",
                         "verified": True},
             "signature": {"checked": True, "ok": True, "pubkey": SPARKLE_PUBKEY_B64,
                           "ed_signature": "c2lnbmVk"},
             "components": {"bin/node": {"identifier": "node", "team": "2DC432GLL2"},
                            "Codex Computer Use.app": {"identifier": None, "team": "2DC432GLL2"}}}
    os.makedirs(os.path.join(work, "recorded"))
    theirs_prov = run("--debug-dump", "vendor-provenance", sent=json.dumps(asked).encode("utf-8")).stdout

    def undated(text):
        return re.sub(rb'"fetched_at": "[0-9TZ:-]{20}"', b'"fetched_at": "<now>"', text)

    theirs_undated = undated(theirs_prov)
    prov_write_inv = (b"<now>" in theirs_undated and b'"tool": "codex-computer-use"' in theirs_prov
                      and b"tools/fetch-vendor.py" not in theirs_prov)
    expected_log = ["wrote %s" % os.path.join(work, "recorded", "provenance.json")]
    sec.compare(
        "provenance-write",
        "provenance.json is written the same, byte for byte but for the time",
        {"bytes": theirs_undated, "log": expected_log}, ph,
        extra_ok=prov_write_inv,
        detail=lambda _ours, _got: theirs_prov.decode("utf-8", "replace"))

    # Replacing the tree in use stops what runs the old one. Here it only says so.
    os.symlink(home_tree, os.path.join(work, "tree-link"))
    replaced = [home_tree, home_tree + "/", os.path.join(work, "tree-link"),
                "~/.codex-computer-use/vendor/macos", os.path.join(home_tree, "bin", ".."),
                home_tree + ".previous", os.path.join(work, "elsewhere"),
                os.path.join(work, "no such tree"), ""]
    sw_replaced, sw_repl_ok = [], True
    for named in replaced:
        code, said, ok_j = dumped_strict("vendor-replaced", {"tree": named})
        if code != 0 or not ok_j or not isinstance(said, dict):
            sw_repl_ok = False
        sw_replaced.append(said)
    sec.compare(
        "runtime-replaced",
        "what runs the old runtime would be stopped by both for the tree in use, however it is "
        "named, and for no other (%d trees)" % len(replaced),
        sw_replaced, ph,
        extra_ok=sw_repl_ok,
        detail=lambda ours, got: [(n, a, b) for n, a, b in zip(replaced, ours, got) if a != b][:2])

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
        ("install-vendor existing", ["--install-vendor", home_tree], b"already exists; pass --force"),
        ("restore-vendor absent", ["--restore-vendor", absent_tree], b"no previous runtime is kept"),
    ]
    ref_items, ref_inv = [], True
    for tag, argv, expected in refusals:
        theirs = run(*argv)
        sw_t = (theirs.returncode, theirs.stdout, theirs.stderr)
        ref_inv = ref_inv and theirs.returncode == 1 and expected in theirs.stdout
        ref_items.append(("cli refusal :: %s" % tag, sw_t, sw_t))
    compare_multi(
        "--install-vendor and --restore-vendor refuse the same from both engines",
        ref_items, ref_inv)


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


def _read_ascii_keyboard():
    """Read selected input sources from HIToolbox preferences (stdlib only)."""
    try:
        exported = subprocess.run(["defaults", "export", "com.apple.HIToolbox", "-"],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, timeout=5).stdout
        sources = plistlib.loads(exported).get("AppleSelectedInputSources") or []
        kinds = [source.get("InputSourceKind") for source in sources
                 if isinstance(source, dict)]
    except Exception:
        return False
    return ("Keyboard Layout" in kinds
            and not any(kind in ("Input Mode", "Keyboard Input Method") for kind in kinds))


def check_type(session, args):
    """type_text must deliver every kind of text, and say how it did.

    Opt-in because it writes into the target app's focused element.
    """
    app = args.type_app
    print("== type_text(%s)" % app)
    plain = _read_ascii_keyboard()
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
    service_idle()
    one_shot = dict(env, CUA_DAEMON_IDLE="0")
    print("== cli, one process per call (CUA_DAEMON_IDLE=0)")
    check_cli_list_tools(one_shot)
    check_cli_preflight(one_shot, state_dir)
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
    check("it leaves nothing running", service_idle(), _service_pids())


# The `cua` binary under test, populated by main().
PROGRAM = []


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
    done = subprocess.run(PROGRAM + ["--manage", operation], env=env, stdout=subprocess.PIPE,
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


def _service_pids():
    """PIDs of any running SkyComputerUseService instances (stdlib only)."""
    try:
        out = subprocess.run(
            ["/usr/bin/pgrep", "-f", "Codex Computer Use.app/Contents/MacOS/SkyComputerUseService"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=10).stdout.decode("utf-8", "replace")
    except OSError:
        return []
    return [int(token) for token in out.split() if token.isdigit()]


def check_cli_preflight(env, state_dir):
    """The check connects for real, so the service it started has a client to see leave."""
    trace = os.path.join(state_dir, "appserver-shim.log")
    before = _line_count(trace)
    ran = run_cli(env, "--preflight", timeout=120)
    said = ran.stdout.decode("utf-8", "replace")
    check("--preflight goes through the bridge and the app-server",
          ran.returncode == 0 and "bridge         running" in said
          and "app_server     reachable" in said, said[-400:])
    wrapper = (_read(os.path.join(state_dir, "bin", "codex")) or b"").decode("utf-8", "replace")
    check("the codex the service found was cua, and it was asked",
          _wrapper_runs(wrapper, PROGRAM[0]) and _line_count(trace) > before,
          "%d -> %d" % (before, _line_count(trace)))
    deadline = time.time() + 5
    while _service_pids() and time.time() < deadline:
        time.sleep(0.2)
    check("and leaves no service running behind it", not _service_pids(), _service_pids())


def service_idle(seconds=10):
    """True once no service instance is left (it goes when its last client has)."""
    end = time.time() + seconds
    while _service_pids() and time.time() < end:
        time.sleep(0.2)
    return not _service_pids()


def check_cli_start_asked_again(env):
    """launchd does nothing with a kickstart for a job it still counts as running, as it
    does one that is just exiting. What that leaves is a wait for a service nobody is
    starting, so the wait has to notice and ask again, well before the grace runs out."""
    service_idle()
    try:
        again = json.loads(run_cli(env, "--debug-dump", "asked-again", timeout=120)
                           .stdout.decode("utf-8"))
    except ValueError:
        again = {}
    check("a start launchd did not act on is asked for again (up after %s s)" % again.get("seconds"),
          again.get("up") is True and again.get("askedAgain") == 1
          and again.get("seconds", 99) < 3, again)


def check_cli_status(env):
    try:
        raw_status = json.loads(run_cli(env, "--status").stdout.decode("utf-8"))
    except ValueError:
        raw_status = {}
    shown = {key: raw_status.get(key) for key in ("engine", "bridge", "appServerReachable")}
    check("--status reports a running bridge and a reachable app-server",
          shown == {"engine": "native", "bridge": "running", "appServerReachable": True}, shown)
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


def check_console(cua):
    """The console app must build, and drive the engine's --manage the way it does live."""
    print("== CUA Console (app/)")
    package = os.path.join(ROOT, "app")
    try:
        built = subprocess.run(["swift", "build", "--package-path", package],
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, timeout=900)
    except OSError as exc:
        print("      (no Swift toolchain: %s; skipped)" % exc)
        return
    if not check("the app builds", built.returncode == 0, built.stdout.decode("utf-8")[-300:]):
        return
    bin_path = subprocess.run(["swift", "build", "--package-path", package, "--show-bin-path"],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=60).stdout.decode("utf-8").strip()
    state = tempfile.mkdtemp(prefix="cua-console-")
    try:
        with open(os.path.join(state, "approvals.json"), "w", encoding="utf-8") as fh:
            # Temporary ones: an "accepted" would be moved onto the lists at once.
            later = {"until": int(time.time()) + 3600}
            json.dump({"browser:read:example.com": later, "browser:write:example.org": later,
                       "com.apple.Preview": later}, fh)
        clean = {key: value for key, value in os.environ.items()
                 if not key.startswith(("CUA_", "CODEX_"))}
        console = os.path.join(bin_path or os.path.join(package, ".build", "debug"), "CUAConsole")
        ran = subprocess.run([console, "--selftest"], stdin=subprocess.DEVNULL,
                             env=dict(clean, CUA_MCP_STATE_DIR=state, CUA_CONSOLE_ENGINE=cua),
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
