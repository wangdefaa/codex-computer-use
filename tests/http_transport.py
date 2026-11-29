#!/usr/bin/env python3
"""End-to-end tests for MCP over HTTP (`cua --http`) in the Swift engine.

Starts `cua --http --port <free>` in an isolated scratch folder and exercises
the listener, token rules, all 17 HTTP validation rules, slow-client timeout,
17-connection cap, stdio response parity, 202 notifications, pre-service tool
errors, audit throttling, token secrecy and SIGTERM shutdown over raw sockets,
then a token of the user's own and `--bind`.
Never touches the Computer Use service, a browser, launchctl or the real HOME,
and listens on 127.0.0.1 only.

    /usr/bin/python3 -B tests/http_transport.py "$NAT"
    /usr/bin/python3 -B tests/http_transport.py "$NAT" --wide

`--wide` also listens on 0.0.0.0 and on this Mac's own address for a few seconds
each (a random token, an empty policy): other machines can reach that, so it is
asked for, and it is skipped while the system firewall is on, which would put a
dialog on the screen.
"""

import argparse
import base64
import errno
import json
import os
import secrets
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

PASS, FAIL = "\033[32mPASS\033[0m", "\033[31mFAIL\033[0m"
failures = []


def check(label, condition, detail=""):
    print("  [%s] %s%s" % (PASS if condition else FAIL, label,
                           "" if condition else "  <- " + str(detail)[:300]))
    if not condition:
        failures.append(label)
    return condition


def pick_free_port():
    for _ in range(32):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        if 1024 <= port <= 65535:
            return port
    raise RuntimeError("could not allocate an unprivileged loopback port")


def parse_http_response(raw):
    """Parse raw HTTP/1.1 response bytes into (status, reason, headers_list, headers_map, body_bytes)."""
    sep = raw.find(b"\r\n\r\n")
    if sep < 0:
        return None
    head = raw[:sep].decode("iso-8859-1")
    body = raw[sep + 4:]
    lines = head.split("\r\n")
    status_parts = lines[0].split(" ", 2)
    if len(status_parts) < 2 or status_parts[0] != "HTTP/1.1":
        return None
    code = int(status_parts[1])
    reason = status_parts[2] if len(status_parts) > 2 else ""
    headers_list = []
    headers_map = {}
    for line in lines[1:]:
        name, val = line.split(":", 1)
        val = val.strip(" \t")
        headers_list.append((name, val))
        headers_map[name.lower()] = val
    return code, reason, headers_list, headers_map, body


def send_raw(port, payload, half_close=False, timeout=5.0, host="127.0.0.1"):
    sock = socket.create_connection((host, port), timeout=timeout)
    try:
        sock.settimeout(timeout)
        if payload:
            sock.sendall(payload)
        if half_close:
            sock.shutdown(socket.SHUT_WR)
        chunks = []
        while True:
            data = sock.recv(65536)
            if not data:
                break
            chunks.append(data)
        return b"".join(chunks)
    finally:
        sock.close()


def build_request(port, token, method="POST", target="/mcp", version="HTTP/1.1",
                  headers=None, body=b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
                  line_end="\r\n", empty_end=None):
    if headers is None:
        headers = [
            ("Host", "127.0.0.1:%d" % port),
            ("Authorization", "Bearer %s" % token),
            ("Content-Length", str(len(body))),
            ("Content-Type", "application/json"),
        ]
    head = "%s %s %s%s" % (method, target, version, line_end)
    for name, value in headers:
        head += "%s: %s%s" % (name, value, line_end)
    head += line_end if empty_end is None else empty_end
    return head.encode("utf-8") + body


def check_common_headers(parsed):
    if parsed is None:
        return False
    code, _, headers_list, hmap, body = parsed
    if any(name.lower().startswith("access-control-") for name, _ in headers_list):
        return False
    if hmap.get("connection") != "close":
        return False
    if hmap.get("cache-control") != "no-store":
        return False
    if hmap.get("x-content-type-options") != "nosniff":
        return False
    if hmap.get("content-length") != str(len(body)):
        return False
    if body:
        if hmap.get("content-type") != "application/json":
            return False
    else:
        if "content-type" in hmap:
            return False
    return True


def run_cli_and_token_fault_checks(cua, base_env, work):
    print("== CLI flags, debug dumps and token file faults")
    # 1. --http-status before state directory exists changes nothing.
    fresh_state = os.path.join(work, "uncreated-state")
    env_status = dict(base_env, CUA_MCP_STATE_DIR=fresh_state,
                      CUA_MCP_POLICY=os.path.join(fresh_state, "policy.json"))
    res = subprocess.run([cua, "--http-status"], stdin=subprocess.DEVNULL,
                         capture_output=True, timeout=15, env=env_status)
    status_obj = json.loads(res.stdout.decode("utf-8")) if res.returncode == 0 else {}
    check("--http-status prints JSON and creates nothing on disk",
          res.returncode == 0
          and status_obj.get("installed") is False
          and status_obj.get("port") == 47318
          and status_obj.get("url") == "http://127.0.0.1:47318/mcp"
          and status_obj.get("tokenPresent") is False
          and not os.path.exists(fresh_state),
          (res.returncode, status_obj))

    # 2. Port validation (exit 2).
    bad_ports = [
        ([cua, "--http", "--port", "80"], base_env),
        ([cua, "--http", "--port", "65536"], base_env),
        ([cua, "--http", "--port", "notanumber"], base_env),
        ([cua, "--http"], dict(base_env, CUA_HTTP_PORT="1023")),
        ([cua, "--install-http", "--port", "0"], base_env),
    ]
    codes = [subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True,
                            timeout=15, env=env).returncode for cmd, env in bad_ports]
    check("ports outside 1024...65535 or non-numeric exit with usage status 2",
          codes == [2, 2, 2, 2, 2], codes)

    # 3. Debug dumps: http-decide and http-agent-plist.
    tok = "a" * 64
    raw_ping = build_request(47318, tok)
    decide_in = json.dumps({
        "request": base64.b64encode(raw_ping).decode("ascii"),
        "port": 47318,
        "token": tok,
    }).encode("utf-8")
    decide_out = subprocess.run([cua, "--debug-dump", "http-decide"], input=decide_in,
                                capture_output=True, timeout=15, env=env_status)
    decide_json = json.loads(decide_out.stdout.decode("utf-8"))
    plist_out = subprocess.run([cua, "--debug-dump", "http-agent-plist"],
                               input=b'{"port": 48999}', capture_output=True,
                               timeout=15, env=env_status)
    plist_json = json.loads(plist_out.stdout.decode("utf-8"))
    check("--debug-dump http-decide and http-agent-plist work purely without creating state",
          decide_out.returncode == 0
          and decide_json == {"dispatch": {"jsonrpc": "2.0", "id": 1, "method": "ping"}}
          and plist_out.returncode == 0
          and "<string>48999</string>" in plist_json.get("plist", "")
          and plist_json.get("path", "").endswith("/Library/LaunchAgents/com.codex-computer-use.http.plist")
          and not os.path.exists(fresh_state),
          (decide_json, plist_json))

    # 4. Token faults prevent startup (exit 1, naming file and fault, never content).
    fault_dir = os.path.join(work, "token-faults")
    os.makedirs(fault_dir, exist_ok=True)
    token_path = os.path.join(fault_dir, "http-token")
    fault_env = dict(base_env, CUA_MCP_STATE_DIR=fault_dir,
                     CUA_MCP_POLICY=os.path.join(fault_dir, "policy.json"))
    secret_marker = "0123456789abcdef" * 3 + "0123 56789abcdeg"  # a space: no token has one
    valid_hex = "fedcba9876543210" * 4

    # 4a: group/other permission bit (0644)
    with open(token_path, "w", encoding="utf-8") as fh:
        fh.write(valid_hex + "\n")
    os.chmod(token_path, 0o644)
    r_perm = subprocess.run([cua, "--http", "--port", "47319"], stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=15, env=fault_env)
    os.remove(token_path)

    # 4b: symlink
    real_tok = os.path.join(work, "real-tok")
    with open(real_tok, "w", encoding="utf-8") as fh:
        fh.write(valid_hex + "\n")
    os.chmod(real_tok, 0o600)
    os.symlink(real_tok, token_path)
    r_link = subprocess.run([cua, "--http", "--port", "47319"], stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=15, env=fault_env)
    os.remove(token_path)

    # 4c: malformed content
    with open(token_path, "w", encoding="utf-8") as fh:
        fh.write(secret_marker + "\n")
    os.chmod(token_path, 0o600)
    r_bad = subprocess.run([cua, "--http", "--port", "47319"], stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=15, env=fault_env)
    os.remove(token_path)

    check("faulty http-token (mode 0644, symlink, a line that is no token) exits 1 naming the file and never its content",
          [r_perm.returncode, r_link.returncode, r_bad.returncode] == [1, 1, 1]
          and all(token_path.encode("utf-8") in r.stderr for r in (r_perm, r_link, r_bad))
          and all(valid_hex.encode("utf-8") not in r.stderr and secret_marker.encode("utf-8") not in r.stderr
                  for r in (r_perm, r_link, r_bad)),
          [r.stderr.decode("utf-8", "replace") for r in (r_perm, r_link, r_bad)])


def own_address():
    """This Mac's address on the network it reaches others by, or None. Sends nothing."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.0.2.1", 9))
        found = probe.getsockname()[0]
    except OSError:
        return None
    finally:
        probe.close()
    return None if found.startswith("127.") or found == "0.0.0.0" else found


def firewall_on():
    try:
        said = subprocess.run(["/usr/libexec/ApplicationFirewall/socketfilterfw", "--getglobalstate"],
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return True
    return "disabled" not in said.lower()


class Listener:
    """`cua --http` with `arguments`, up once `host:port` takes a connection."""

    def __init__(self, cua, env, port, arguments=(), host="127.0.0.1"):
        self.port, self.host, self.said = port, host, []
        self.proc = subprocess.Popen([cua, "--http", "--port", str(port)] + list(arguments),
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.PIPE, env=env)
        self.reader = threading.Thread(target=lambda: self.said.extend(iter(self.proc.stderr.readline, b"")),
                                       daemon=True)
        self.reader.start()
        self.ready = False
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and self.proc.poll() is None:
            try:
                socket.create_connection((host, port), timeout=0.5).close()
                self.ready = True
                break
            except OSError:
                time.sleep(0.05)

    def status(self, token, host_header=None, to=None):
        """The status of one ping sent to `to` (default: where it listens), or the error."""
        named = host_header or "%s:%d" % (self.host, self.port)
        body = b'{"jsonrpc":"2.0","id":1,"method":"ping"}'
        raw = build_request(self.port, token, headers=[
            ("Host", named), ("Authorization", "Bearer %s" % token),
            ("Content-Length", str(len(body))), ("Content-Type", "application/json")], body=body)
        try:
            parsed = parse_http_response(send_raw(self.port, raw, host=to or self.host))
        except OSError as exc:
            return exc.errno
        return parsed[0] if parsed else None

    def listening(self):
        """What lsof says this process listens on, e.g. ['127.0.0.1:47318'] or ['*:47318']."""
        lsof = subprocess.run(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN"], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=15)
        rows = [line.split() for line in lsof.stdout.splitlines()[1:]]
        return [row[8] for row in rows if len(row) >= 9 and row[1] == str(self.proc.pid) and row[4] == "IPv4"]

    def stop(self):
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=3)
        self.reader.join(timeout=2)
        return b"".join(self.said).decode("utf-8", "replace")


def taken(address, port):
    """What stops another process from listening on address:port right now: an errno,
    or None when nothing does. SO_REUSEADDR is set, which is all it takes to bind
    127.0.0.1:port beside a socket that is on 0.0.0.0:port alone."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind((address, port))
        probe.listen(1)
        return None
    except OSError as error:
        return error.errno
    finally:
        probe.close()


def run_place_checks(cua, env, work, state_dir, old_token, wide):
    """A token of the user's own, and a listener told where to be."""
    print("== a token of the user's own, and --bind")
    token_file = os.path.join(state_dir, "http-token")

    def run(arguments, given=None, extra=None):
        return subprocess.run([cua] + arguments, input=given, stdin=None if given is not None else subprocess.DEVNULL,
                              capture_output=True, timeout=20, env=dict(env, **(extra or {})))

    # No address but an IPv4 one, whichever way it is named. Nothing is started.
    wrong = [run(["--http", "--bind", "localhost"]), run(["--http", "--bind", "::1"]),
             run(["--http", "--bind=1.2.3"]), run(["--http", "--bind"]),
             run(["--http"], extra={"CUA_HTTP_BIND": "everywhere"}),
             run(["--http-status", "--bind", "127.0.0.1"])]
    check("an address that is not IPv4, or --bind without --http, exits with usage status 2",
          [r.returncode for r in wrong] == [2] * len(wrong), [r.returncode for r in wrong])

    plist = run(["--debug-dump", "http-agent-plist"], given=b'{"port": 48999, "bind": "192.168.1.20"}')
    plain = run(["--debug-dump", "http-agent-plist"], given=b'{"port": 48999, "bind": "127.0.0.1"}')
    named = run(["--debug-dump", "http-agent-plist"], given=b'{"port": 48999, "bind": "localhost"}')
    plist_text = json.loads(plist.stdout.decode("utf-8")).get("plist", "") if plist.returncode == 0 else ""
    plain_text = json.loads(plain.stdout.decode("utf-8")).get("plist", "") if plain.returncode == 0 else ""

    def decided(address, host):
        asked = json.dumps({"request": base64.b64encode(build_request(47318, "a" * 64, headers=[
            ("Host", host), ("Authorization", "Bearer " + "a" * 64),
            ("Content-Length", "40"), ("Content-Type", "application/json")])).decode("ascii"),
            "port": 47318, "token": "a" * 64, "address": address}).encode("utf-8")
        said = json.loads(run(["--debug-dump", "http-decide"], given=asked).stdout.decode("utf-8"))
        return "dispatch" if "dispatch" in said else said.get("status")

    check("the agent's plist always carries --bind, and Host is judged by the address of the connection",
          "<string>--bind</string>\n\t\t<string>192.168.1.20</string>" in plist_text
          and "<string>48999</string>\n\t\t<string>--bind</string>\n\t\t<string>127.0.0.1</string>" in plain_text
          and named.returncode == 2
          and decided("192.168.1.20", "192.168.1.20:47318") == "dispatch"
          and decided("192.168.1.20", "127.0.0.1:47318") == 403
          and decided("0.0.0.0", "0.0.0.0:47318") == 403
          and decided("127.0.0.1", "127.0.0.1:47318") == "dispatch",
          (plist_text[-300:], named.returncode))

    # The token commands. This HOME has no agent, so launchd is never asked anything.
    own = "My-Own.Token~0123456789+abc/XYZ=="
    set_own = run(["--set-http-token"], given=(own + "\n").encode("ascii"))
    set_said = json.loads(set_own.stdout.decode("utf-8")) if set_own.returncode == 0 else {}
    with open(token_file, "rb") as fh:
        stored = fh.read()
    mode = stat.S_IMODE(os.lstat(token_file).st_mode)
    too_short = "only15chars-abc"
    refusals = [run(["--set-http-token"], given=(too_short + "\n").encode("ascii")),
                run(["--set-http-token"], given=b"with a space in the middle of it\n"),
                run(["--set-http-token"], given=b""),
                run(["--set-http-token=" + own]),
                run(["--set-http-token", own])]
    with open(token_file, "rb") as fh:
        after_refusals = fh.read()
    check("--set-http-token takes the token from stdin, stores it 0600 and says where, never what",
          set_own.returncode == 0 and set_said.get("tokenFile") == token_file and set_said.get("source") == "custom"
          and set_said.get("restarted") is False and stored == (own + "\n").encode("ascii") and mode == 0o600
          and own.encode("ascii") not in set_own.stdout + set_own.stderr
          and sorted(os.listdir(state_dir)).count("http-token.new") == 0,
          (set_own.returncode, set_said, oct(mode), set_own.stderr.decode("utf-8", "replace")))
    check("a token too short, with a space, empty, or given as an argument exits 2 and changes nothing",
          [r.returncode for r in refusals] == [2] * 5 and after_refusals == stored
          and all(too_short.encode("ascii") not in r.stdout + r.stderr for r in refusals),
          [(r.returncode, r.stderr.decode("utf-8", "replace")) for r in refusals])

    fresh = run(["--new-http-token"])
    with open(token_file, "rb") as fh:
        random_token = fh.read().decode("ascii").rstrip("\n")
    check("--new-http-token puts 64 fresh hex digits in its place",
          fresh.returncode == 0 and json.loads(fresh.stdout.decode("utf-8")).get("source") == "random"
          and len(random_token) == 64 and all(c in "0123456789abcdef" for c in random_token)
          and random_token != old_token and random_token.encode("ascii") not in fresh.stdout + fresh.stderr,
          (fresh.returncode, fresh.stderr.decode("utf-8", "replace")))

    again = run(["--set-http-token"], given=own.encode("ascii"))    # no newline at the end
    port = pick_free_port()
    server = Listener(cua, env, port, ["--bind", "127.0.0.1"])
    try:
        check("with a token of the user's own, that token is let in and the ones before it are not",
              again.returncode == 0 and server.ready and server.status(own) == 200
              and server.status(old_token) == 401 and server.status(random_token) == 401
              and server.status(own[:-1]) == 401 and server.status(own + "=") == 401
              and server.listening() == ["127.0.0.1:%d" % port]
              and taken("127.0.0.1", port) == errno.EADDRINUSE,
              (again.returncode, server.ready, server.listening(), taken("127.0.0.1", port)))
    finally:
        output = server.stop()

    records = []
    with open(os.path.join(state_dir, "audit.jsonl"), "r", encoding="utf-8") as fh:
        records = [json.loads(line) for line in fh if line.strip()]
    replaced = [r for r in records if r.get("event") == "http_token"]
    leaked = []
    for dirpath, _, filenames in os.walk(work):
        for fname in filenames:
            full = os.path.join(dirpath, fname)
            if os.path.abspath(full) == os.path.abspath(token_file) or os.path.islink(full):
                continue
            with open(full, "rb") as fh:
                content = fh.read()
            if own.encode("ascii") in content or random_token.encode("ascii") in content:
                leaked.append(full)
    check("each replacement is an audit line with its source alone, and neither token is in any other file or output",
          [r.get("source") for r in replaced] == ["custom", "random", "custom"]
          and all(set(r) == {"event", "source", "ts"} for r in replaced)
          and not leaked and own not in output and random_token not in output,
          (replaced, leaked))

    if not wide:
        return
    print("== --wide: listening where other machines can reach")
    if firewall_on():
        print("  skipped: the system firewall is on, and a listener beyond 127.0.0.1 would raise its dialog")
        return
    # Not the token written above, which anyone can read in this file.
    own = secrets.token_urlsafe(32)
    if run(["--set-http-token"], given=own.encode("ascii")).returncode != 0:
        check("a random token is set for the listeners beyond 127.0.0.1", False)
        return
    lan = own_address()
    port = pick_free_port()
    everywhere = Listener(cua, env, port, ["--bind", "0.0.0.0"])
    try:
        elsewhere = lan or "192.168.250.250"
        held = everywhere.listening()
        check("on 0.0.0.0 each address this Mac has is held by a socket of its own, so nobody else can take one",
              everywhere.ready and "*:%d" % port in held and "127.0.0.1:%d" % port in held
              and (lan is None or "%s:%d" % (lan, port) in held)
              and taken("127.0.0.1", port) == errno.EADDRINUSE
              and (lan is None or taken(lan, port) == errno.EADDRINUSE),
              (everywhere.ready, held, taken("127.0.0.1", port), lan is not None))
        check("on 0.0.0.0 a request is held to the address its connection reached, whichever that is",
              everywhere.ready
              and everywhere.status(own) == 200
              and everywhere.status(own, host_header="%s:%d" % (elsewhere, port)) == 403
              and everywhere.status(own, host_header="localhost:%d" % port) == 403
              and everywhere.status(own, host_header="0.0.0.0:%d" % port) == 403
              and (lan is None or (
                  everywhere.status(own, host_header="%s:%d" % (lan, port), to=lan) == 200
                  and everywhere.status(own, host_header="127.0.0.1:%d" % port, to=lan) == 403
                  and everywhere.status(old_token, host_header="%s:%d" % (lan, port), to=lan) == 401)),
              (everywhere.ready, everywhere.listening(), lan is not None))
    finally:
        said = everywhere.stop()
    check("a listener beyond this Mac says so in its log, once, without the token",
          said.count("listening beyond this Mac") == 1 and own not in said, said[-300:])
    if lan is None:
        print("  skipped: this Mac has no address on a network just now, so none was listened on by itself")
        return
    port = pick_free_port()
    there = Listener(cua, env, port, ["--bind", lan], host=lan)
    try:
        check("on one address of this Mac, only that address answers, and only to its own name",
              there.ready and there.listening() == ["%s:%d" % (lan, port)]
              and there.status(own) == 200
              and there.status(own, host_header="127.0.0.1:%d" % port) == 403
              and there.status(own, to="127.0.0.1") == errno.ECONNREFUSED,
              (there.ready, there.listening()))
    finally:
        there.stop()
    absent = run(["--http", "--port", str(pick_free_port()), "--bind", "192.0.2.77"])
    check("an address this Mac does not have exits 1 with one sentence",
          absent.returncode == 1 and absent.stderr.decode("utf-8", "replace").strip().count("\n") == 0
          and b"192.0.2.77" in absent.stderr,
          (absent.returncode, absent.stderr.decode("utf-8", "replace")))


def stdio_answers(cua, env, messages):
    payload = ("\n".join(json.dumps(m) for m in messages) + "\n").encode("utf-8")
    done = subprocess.run([cua], input=payload, capture_output=True, timeout=30, env=env)
    out = {}
    for line in done.stdout.decode("utf-8").splitlines():
        if line.strip():
            parsed = json.loads(line)
            out[parsed["id"]] = parsed
    return done.returncode, out


def main():
    parser = argparse.ArgumentParser(description="End-to-end HTTP transport tests for cua.")
    parser.add_argument("cua", metavar="CUA", help="path to the built cua executable")
    parser.add_argument("--wide", action="store_true",
                        help="also listen on 0.0.0.0 and on this Mac's own address, briefly")
    args = parser.parse_args()

    cua = os.path.abspath(args.cua)
    if not check("cua binary exists and is executable", os.path.isfile(cua) and os.access(cua, os.X_OK), cua):
        return 1

    scratch_parent = os.path.join(ROOT, ".state")
    os.makedirs(scratch_parent, exist_ok=True)
    work = tempfile.mkdtemp(prefix="http-test-", dir=scratch_parent)
    home_dir = os.path.join(work, "home")
    state_dir = os.path.join(work, "state")
    codex_dir = os.path.join(work, "codex")
    policy_path = os.path.join(state_dir, "policy.json")
    os.makedirs(home_dir, exist_ok=True)
    os.makedirs(state_dir, exist_ok=True)
    os.makedirs(codex_dir, exist_ok=True)

    env = dict(os.environ)
    for key in list(env):
        if key.startswith("CUA_HTTP_"):
            env.pop(key, None)
    env["HOME"] = home_dir
    env["CUA_MCP_STATE_DIR"] = state_dir
    env["CUA_MCP_POLICY"] = policy_path
    env["CODEX_HOME"] = codex_dir
    env["CUA_DAEMON_IDLE"] = "0"

    proc = None
    out_lines = []
    err_lines = []

    try:
        run_cli_and_token_fault_checks(cua, env, work)

        print("== starting cua --http")
        port = pick_free_port()
        proc = subprocess.Popen(
            [cua, "--http", "--port", str(port)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )

        def pump(stream, sink):
            for raw in iter(stream.readline, b""):
                sink.append(raw)

        t_out = threading.Thread(target=pump, args=(proc.stdout, out_lines), daemon=True)
        t_err = threading.Thread(target=pump, args=(proc.stderr, err_lines), daemon=True)
        t_out.start()
        t_err.start()

        # Wait for listener to accept connections.
        ready = False
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            try:
                probe = socket.create_connection(("127.0.0.1", port), timeout=0.5)
                probe.close()
                ready = True
                break
            except OSError:
                time.sleep(0.05)

        if not check("cua --http is listening on 127.0.0.1:%d" % port, ready,
                     b"".join(err_lines).decode("utf-8", "replace")):
            return 1

        # Binding the same port again must exit 1 with one sentence.
        dup_bind = subprocess.run([cua, "--http", "--port", str(port)],
                                  stdin=subprocess.DEVNULL, capture_output=True,
                                  timeout=10, env=env)
        dup_err = dup_bind.stderr.decode("utf-8", "replace").strip()
        check("a port already in use exits 1 with one sentence",
              dup_bind.returncode == 1 and "\n" not in dup_err and len(dup_err) > 0,
              (dup_bind.returncode, dup_err))

        # Verify listener is bound to 127.0.0.1 only via lsof.
        lsof = subprocess.run(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN"],
                              stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=15)
        pid_str = str(proc.pid)
        own_listeners = [line for line in lsof.stdout.splitlines()[1:]
                         if len(line.split()) >= 9 and line.split()[1] == pid_str]
        check("lsof -nP -iTCP -sTCP:LISTEN shows 127.0.0.1:%d IPv4 only" % port,
              lsof.returncode == 0 and len(own_listeners) == 1
              and ("127.0.0.1:%d" % port) in own_listeners[0]
              and "IPv4" in own_listeners[0],
              own_listeners or lsof.stderr)

        # Verify token file mode & contents.
        token_file = os.path.join(state_dir, "http-token")
        st = os.lstat(token_file)
        with open(token_file, "rb") as fh:
            raw_token_bytes = fh.read()
        token = raw_token_bytes.decode("ascii").rstrip("\n")
        check("http-token is a 0600 regular file with 64 lowercase hex digits and newline",
              stat.S_ISREG(st.st_mode)
              and stat.S_IMODE(st.st_mode) == 0o600
              and len(raw_token_bytes) == 65
              and raw_token_bytes.endswith(b"\n")
              and len(token) == 64
              and all(c in "0123456789abcdef" for c in token),
              (oct(stat.S_IMODE(st.st_mode)), len(raw_token_bytes)))

        print("== 17-rule validation table over the wire")
        ping_body = b'{"jsonrpc":"2.0","id":1,"method":"ping"}'

        def wire(raw_bytes, half_close=False):
            return parse_http_response(send_raw(port, raw_bytes, half_close=half_close))

        # Rule 1: 16,384-byte head passes; 16,385-byte head -> 431; 65 headers -> 431.
        base_h = (
            "POST /mcp HTTP/1.1\r\n"
            "Host: 127.0.0.1:%d\r\n"
            "Authorization: Bearer %s\r\n"
            "Content-Length: %d\r\n"
            "Content-Type: application/json\r\n"
        ) % (port, token, len(ping_body))
        pad_len = 16384 - len(base_h.encode("ascii")) - len("X-Pad: ") - 4
        r1_ok = wire((base_h + "X-Pad: " + ("x" * pad_len) + "\r\n\r\n").encode("ascii") + ping_body)
        r1_bytes = wire((base_h + "X-Pad: " + ("x" * (pad_len + 1)) + "\r\n\r\n").encode("ascii") + ping_body)
        h64 = [("Host", "127.0.0.1:%d" % port), ("Authorization", "Bearer %s" % token),
               ("Content-Length", str(len(ping_body))), ("Content-Type", "application/json")]
        while len(h64) < 64:
            h64.append(("X-H%d" % len(h64), "1"))
        r1_64 = wire(build_request(port, token, headers=h64, body=ping_body))
        r1_65 = wire(build_request(port, token, headers=h64 + [("X-Overflow", "1")], body=ping_body))
        check("wire rule 1: <=16,384B and <=64 headers get 200; >16,384B or 65 headers get 431",
              r1_ok[0] == 200 and r1_64[0] == 200
              and r1_bytes[0] == 431 and r1_65[0] == 431
              and check_common_headers(r1_bytes) and check_common_headers(r1_65),
              (r1_ok[0], r1_64[0], r1_bytes[0], r1_65[0]))

        # Rule 2: request line syntax / bare LF / NUL -> 400; HTTP/1.0 & HTTP/2.0 -> 505.
        r2_lower = wire(build_request(port, token, method="post"))
        r2_long_target = wire(build_request(port, token, target="/" + ("a" * 2048)))
        r2_bare_lf = wire(build_request(port, token, line_end="\n"))
        r2_nul = wire(build_request(port, token, headers=[
            ("Host", "127.0.0.1:%d" % port), ("X-Nul", "a\x00b"),
            ("Authorization", "Bearer %s" % token),
            ("Content-Length", str(len(ping_body))), ("Content-Type", "application/json"),
        ]))
        r2_10 = wire(build_request(port, token, version="HTTP/1.0"))
        r2_20 = wire(build_request(port, token, version="HTTP/2.0"))
        check("wire rule 2: malformed request line, bare LF or NUL gets 400; HTTP/1.0 and HTTP/2.0 get 505",
              [r2_lower[0], r2_long_target[0], r2_bare_lf[0], r2_nul[0], r2_10[0], r2_20[0]]
              == [400, 400, 400, 400, 505, 505]
              and check_common_headers(r2_lower) and check_common_headers(r2_10))

        # Rule 3: malformed header name & obs-fold -> 400.
        r3_space = wire(("POST /mcp HTTP/1.1\r\nHost : 127.0.0.1:%d\r\n\r\n" % port).encode("ascii"))
        r3_fold = wire(("POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n folded: 1\r\n\r\n" % port).encode("ascii"))
        check("wire rule 3: space before colon and header folding get 400",
              r3_space[0] == 400 and r3_fold[0] == 400 and check_common_headers(r3_space))

        # Rule 4: missing or duplicate Host -> 400.
        r4_missing = wire(build_request(port, token, headers=[
            ("Authorization", "Bearer %s" % token),
            ("Content-Length", str(len(ping_body))), ("Content-Type", "application/json"),
        ]))
        r4_dup = wire(build_request(port, token, headers=[
            ("Host", "127.0.0.1:%d" % port), ("Host", "127.0.0.1:%d" % port),
            ("Authorization", "Bearer %s" % token),
            ("Content-Length", str(len(ping_body))), ("Content-Type", "application/json"),
        ]))
        check("wire rule 4: missing or duplicate Host gets 400",
              r4_missing[0] == 400 and r4_dup[0] == 400)

        # Rule 5: only 127.0.0.1:<port>; localhost and any other Host -> 403 (even with a bad token).
        r5_localhost = wire(build_request(port, token, headers=[
            ("Host", "LOCALHOST:%d" % port),
            ("Authorization", "Bearer %s" % token),
            ("Content-Length", str(len(ping_body))), ("Content-Type", "application/json"),
        ]))
        r5_bad = wire(build_request(port, token, headers=[
            ("Host", "evil.example:%d" % port),
            ("Authorization", "Bearer wrong"),
            ("Content-Length", str(len(ping_body))), ("Content-Type", "application/json"),
        ]))
        r5_noport = wire(build_request(port, token, headers=[
            ("Host", "127.0.0.1"),
            ("Authorization", "Bearer %s" % token),
            ("Content-Length", str(len(ping_body))), ("Content-Type", "application/json"),
        ]))
        check("wire rule 5: localhost, a foreign or a portless Host gets 403 ahead of the token check",
              r5_localhost[0] == 403 and r5_bad[0] == 403 and r5_noport[0] == 403
              and check_common_headers(r5_bad))

        # Rule 6: any Origin (including empty, null, own address) -> 403 ahead of token check.
        r6_cases = [
            wire(build_request(port, token, headers=[
                ("Host", "127.0.0.1:%d" % port), ("Origin", origin_val),
                ("Authorization", "Bearer wrong"),
                ("Content-Length", str(len(ping_body))), ("Content-Type", "application/json"),
            ]))
            for origin_val in ("", "null", "http://127.0.0.1:%d" % port, "https://evil.example")
        ]
        check("wire rule 6: any Origin header gets 403",
              all(r[0] == 403 and check_common_headers(r) for r in r6_cases))

        # Rule 7: missing, duplicate or wrong Authorization -> 401 + WWW-Authenticate: Bearer.
        r7_missing = wire(build_request(port, token, headers=[
            ("Host", "127.0.0.1:%d" % port),
            ("Content-Length", str(len(ping_body))), ("Content-Type", "application/json"),
        ]))
        r7_wrong = wire(build_request(port, "f" * 64, target="/not-mcp"))
        r7_dup = wire(build_request(port, token, headers=[
            ("Host", "127.0.0.1:%d" % port),
            ("Authorization", "Bearer %s" % token), ("Authorization", "Bearer %s" % token),
            ("Content-Length", str(len(ping_body))), ("Content-Type", "application/json"),
        ]))
        check("wire rule 7: missing, wrong or duplicate Authorization gets 401 with WWW-Authenticate: Bearer",
              all(r[0] == 401 and r[3].get("www-authenticate") == "Bearer" and check_common_headers(r)
                  for r in (r7_missing, r7_wrong, r7_dup)))

        # Rule 8: target != /mcp -> 404.
        r8_cases = [wire(build_request(port, token, method="GET", target=t))
                    for t in ("/", "/mcp/", "/mcp?a=1", "/MCP")]
        check("wire rule 8: any target other than /mcp gets 404 ahead of method check",
              all(r[0] == 404 and check_common_headers(r) for r in r8_cases))

        # Rule 9: non-POST -> 405 with Allow: POST.
        r9_get = wire(build_request(port, token, method="GET", headers=[
            ("Host", "127.0.0.1:%d" % port), ("Authorization", "Bearer %s" % token),
        ], body=b""))
        r9_del = wire(build_request(port, token, method="DELETE", headers=[
            ("Host", "127.0.0.1:%d" % port), ("Authorization", "Bearer %s" % token),
        ], body=b""))
        check("wire rule 9: GET and DELETE on /mcp get 405 with Allow: POST",
              r9_get[0] == 405 and r9_get[3].get("allow") == "POST"
              and r9_del[0] == 405 and r9_del[3].get("allow") == "POST"
              and check_common_headers(r9_get))

        # Rule 10: Transfer-Encoding -> 400.
        r10 = wire(build_request(port, token, headers=[
            ("Host", "127.0.0.1:%d" % port), ("Authorization", "Bearer %s" % token),
            ("Transfer-Encoding", "chunked"),
        ], body=b""))
        check("wire rule 10: Transfer-Encoding gets 400", r10[0] == 400 and check_common_headers(r10))

        # Rule 11: missing Content-Length -> 411.
        r11 = wire(build_request(port, token, headers=[
            ("Host", "127.0.0.1:%d" % port), ("Authorization", "Bearer %s" % token),
            ("Content-Type", "application/json"),
        ], body=b""))
        check("wire rule 11: missing Content-Length gets 411", r11[0] == 411 and check_common_headers(r11))

        # Rule 12: duplicate, non-digit or 10-digit Content-Length -> 400.
        r12_dup = wire(build_request(port, token, headers=[
            ("Host", "127.0.0.1:%d" % port), ("Authorization", "Bearer %s" % token),
            ("Content-Length", "2"), ("Content-Length", "2"),
            ("Content-Type", "application/json"),
        ], body=b"{}"))
        r12_10digits = wire(build_request(port, token, headers=[
            ("Host", "127.0.0.1:%d" % port), ("Authorization", "Bearer %s" % token),
            ("Content-Length", "1000000000"),
            ("Content-Type", "application/json"),
        ], body=b""))
        check("wire rule 12: duplicate or 10-digit Content-Length gets 400",
              r12_dup[0] == 400 and r12_10digits[0] == 400)

        # Rule 13: Content-Length > 8,388,608 -> 413 decided before reading body.
        r13 = wire(build_request(port, token, headers=[
            ("Host", "127.0.0.1:%d" % port), ("Authorization", "Bearer %s" % token),
            ("Content-Length", "8388609"),
            ("Content-Type", "application/json"),
        ], body=b""))
        check("wire rule 13: Content-Length 8,388,609 gets 413 immediately without body bytes",
              r13[0] == 413 and check_common_headers(r13))

        # Rule 14: Content-Type application/json; params -> 200; wrong/missing/dup -> 415.
        r14_ok = wire(build_request(port, token, headers=[
            ("Host", "127.0.0.1:%d" % port), ("Authorization", "Bearer %s" % token),
            ("Content-Length", str(len(ping_body))),
            ("Content-Type", "APPLICATION/JSON; charset=utf-8"),
        ], body=ping_body))
        r14_bad = wire(build_request(port, token, headers=[
            ("Host", "127.0.0.1:%d" % port), ("Authorization", "Bearer %s" % token),
            ("Content-Length", str(len(ping_body))),
            ("Content-Type", "text/plain"),
        ], body=ping_body))
        r14_dup = wire(build_request(port, token, headers=[
            ("Host", "127.0.0.1:%d" % port), ("Authorization", "Bearer %s" % token),
            ("Content-Length", str(len(ping_body))),
            ("Content-Type", "application/json"), ("Content-Type", "application/json"),
        ], body=ping_body))
        check("wire rule 14: application/json; charset=utf-8 gets 200; wrong or duplicate Content-Type gets 415",
              r14_ok[0] == 200 and r14_bad[0] == 415 and r14_dup[0] == 415
              and check_common_headers(r14_bad))

        # Rule 15: invalid UTF-8 / malformed JSON -> 400 -32700 Parse error; trailing bytes past Content-Length ignored.
        r15_utf8 = wire(build_request(port, token, body=b"{\xff}"))
        r15_json = wire(build_request(port, token, body=b"{broken"))
        r15_short = wire(build_request(port, token, headers=[
            ("Host", "127.0.0.1:%d" % port), ("Authorization", "Bearer %s" % token),
            ("Content-Length", "50"), ("Content-Type", "application/json"),
        ], body=b"{}"), half_close=True)
        r15_extra = wire(build_request(port, token, headers=[
            ("Host", "127.0.0.1:%d" % port), ("Authorization", "Bearer %s" % token),
            ("Content-Length", str(len(ping_body))), ("Content-Type", "application/json"),
        ], body=ping_body + b"EXTRA IGNORED BYTES"))
        expected_parse_err = {"jsonrpc": "2.0", "id": None,
                              "error": {"code": -32700, "message": "Parse error"}}
        check("wire rule 15: bad UTF-8, broken or short JSON gets 400 -32700; bytes after Content-Length are ignored",
              r15_extra[0] == 200
              and all(r[0] == 400 and json.loads(r[4].decode("utf-8")) == expected_parse_err
                      and check_common_headers(r)
                      for r in (r15_utf8, r15_json, r15_short)))

        # Rule 16: non-object JSON (batch array, scalar) -> 400 -32600 Invalid Request.
        r16_batch = wire(build_request(port, token, body=b'[{"jsonrpc":"2.0","id":1,"method":"ping"}]'))
        r16_scalar = wire(build_request(port, token, body=b'"hello"'))
        expected_inv_req = {"jsonrpc": "2.0", "id": None,
                            "error": {"code": -32600, "message": "Invalid Request"}}
        check("wire rule 16: batch array and JSON scalar get 400 -32600 Invalid Request",
              all(r[0] == 400 and json.loads(r[4].decode("utf-8")) == expected_inv_req
                  and check_common_headers(r)
                  for r in (r16_batch, r16_scalar)))

        # Rule 17: MCP-Protocol-Version supported -> 200; unsupported or duplicate -> 400.
        r17_ok = wire(build_request(port, token, headers=[
            ("Host", "127.0.0.1:%d" % port), ("Authorization", "Bearer %s" % token),
            ("Content-Length", str(len(ping_body))), ("Content-Type", "application/json"),
            ("MCP-Protocol-Version", "2025-06-18"),
        ], body=ping_body))
        r17_bad = wire(build_request(port, token, headers=[
            ("Host", "127.0.0.1:%d" % port), ("Authorization", "Bearer %s" % token),
            ("Content-Length", str(len(ping_body))), ("Content-Type", "application/json"),
            ("MCP-Protocol-Version", "2099-01-01"),
        ], body=ping_body))
        r17_dup = wire(build_request(port, token, headers=[
            ("Host", "127.0.0.1:%d" % port), ("Authorization", "Bearer %s" % token),
            ("Content-Length", str(len(ping_body))), ("Content-Type", "application/json"),
            ("MCP-Protocol-Version", "2025-06-18"), ("mcp-protocol-version", "2025-06-18"),
        ], body=ping_body))
        check("wire rule 17: supported MCP-Protocol-Version gets 200; unsupported or duplicate gets 400",
              r17_ok[0] == 200 and r17_bad[0] == 400 and r17_dup[0] == 400
              and check_common_headers(r17_bad))

        print("== MCP parity with stdio, 202 notifications/responses and tool errors")
        rpc_messages = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                        "clientInfo": {"name": "http-test", "version": "1.0"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 4, "method": "sampling/createMessage", "params": {}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
             "params": {"name": "click", "arguments": {}}},
        ]
        stdio_rc, stdio_map = stdio_answers(cua, env, rpc_messages)
        http_map = {}
        http_codes = {}
        for msg in rpc_messages:
            resp = wire(build_request(port, token, body=json.dumps(msg).encode("utf-8")))
            http_codes[msg["id"]] = resp[0]
            http_map[msg["id"]] = json.loads(resp[4].decode("utf-8")) if check_common_headers(resp) else None

        check("initialize, ping, tools/list and unknown method match stdio answers identically",
              stdio_rc == 0
              and all(http_codes[i] == 200 and http_map[i] == stdio_map[i] for i in (1, 2, 3, 4)),
              [(i, http_map.get(i), stdio_map.get(i)) for i in (1, 2, 3, 4)
               if http_map.get(i) != stdio_map.get(i)])

        click_reply = http_map.get(5) or {}
        click_result = click_reply.get("result") or {}
        check("click with no app returns HTTP 200 with MCP tool isError=True matching stdio",
              http_codes.get(5) == 200
              and click_reply == stdio_map.get(5)
              and click_result.get("isError") is True
              and "app is required" in ((click_result.get("content") or [{}])[0].get("text") or ""),
              click_reply)

        # Verify policy.json is re-read on every call (broken policy blocks, fixing restores).
        with open(policy_path, "w", encoding="utf-8") as fh:
            fh.write('{"mode": "not-a-mode"}')
        broken_call = wire(build_request(
            port, token,
            body=json.dumps(rpc_messages[4]).encode("utf-8"),
        ))
        os.remove(policy_path)
        restored_call = wire(build_request(
            port, token,
            body=json.dumps(rpc_messages[4]).encode("utf-8"),
        ))
        broken_text = (((json.loads(broken_call[4].decode("utf-8")).get("result") or {})
                        .get("content") or [{}])[0].get("text") or "")
        restored_text = (((json.loads(restored_call[4].decode("utf-8")).get("result") or {})
                          .get("content") or [{}])[0].get("text") or "")
        check("policy.json is re-read on each engine call without restarting the server",
              broken_call[0] == 200 and "Nothing runs until the policy file is fixed." in broken_text
              and restored_call[0] == 200 and restored_text == "app is required",
              (broken_text, restored_text))

        notif = wire(build_request(
            port, token,
            body=b'{"jsonrpc":"2.0","method":"notifications/initialized"}',
        ))
        client_resp = wire(build_request(
            port, token,
            body=b'{"jsonrpc":"2.0","id":99,"result":{}}',
        ))
        check("a notification and a JSON-RPC response both get 202 Accepted with empty body",
              notif[0] == 202 and notif[4] == b"" and check_common_headers(notif)
              and client_resp[0] == 202 and client_resp[4] == b"" and check_common_headers(client_resp),
              (notif, client_resp))

        print("== 17 simultaneous connections")
        held = []
        partial_prefix = ("POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n" % port).encode("ascii")
        try:
            for idx in range(16):
                s = socket.create_connection(("127.0.0.1", port), timeout=5.0)
                s.settimeout(5.0)
                s.sendall(partial_prefix)
                held.append(s)
            # Give the accept loop a moment to register all 16 open connections.
            time.sleep(0.1)

            extra = socket.create_connection(("127.0.0.1", port), timeout=2.0)
            extra.settimeout(2.0)
            try:
                t_extra = time.monotonic()
                extra_data = extra.recv(1024)
                extra_elapsed = time.monotonic() - t_extra
            except ConnectionResetError:
                extra_data = b""
                extra_elapsed = 0.0
            finally:
                extra.close()

            check("the 17th open connection is closed at once with no response",
                  extra_data == b"" and extra_elapsed < 1.0,
                  (extra_data, extra_elapsed))

            # Complete all 16 held connections and verify every one is answered 200.
            completed_ok = 0
            for idx, s in enumerate(held):
                body_bytes = json.dumps({"jsonrpc": "2.0", "id": 100 + idx, "method": "ping"}).encode("utf-8")
                rest = (
                    "Authorization: Bearer %s\r\n"
                    "Content-Length: %d\r\n"
                    "Content-Type: application/json\r\n\r\n"
                ) % (token, len(body_bytes))
                s.sendall(rest.encode("ascii") + body_bytes)
                chunks = []
                while True:
                    d = s.recv(4096)
                    if not d:
                        break
                    chunks.append(d)
                parsed = parse_http_response(b"".join(chunks))
                if parsed and parsed[0] == 200 and json.loads(parsed[4].decode("utf-8")).get("id") == 100 + idx:
                    completed_ok += 1
            check("all 16 open connections still get 200 answers", completed_ok == 16, completed_ok)
        finally:
            for s in held:
                try:
                    s.close()
                except OSError:
                    pass

        print("== slow client 10 s timeout while serving another client")
        slow = socket.create_connection(("127.0.0.1", port), timeout=15.0)
        try:
            slow.settimeout(15.0)
            t_slow = time.monotonic()
            slow.sendall(partial_prefix)
            time.sleep(1.0)

            meanwhile_t0 = time.monotonic()
            meanwhile = wire(build_request(port, token, body=ping_body))
            meanwhile_dt = time.monotonic() - meanwhile_t0
            check("another client is served quickly while a slow client holds a connection",
                  meanwhile is not None and meanwhile[0] == 200 and meanwhile_dt < 2.0,
                  (meanwhile and meanwhile[0], meanwhile_dt))

            slow_bytes = slow.recv(4096)
            slow_total = time.monotonic() - t_slow
            check("the slow client is dropped at ~10 s with no response",
                  slow_bytes == b"" and 9.0 <= slow_total <= 12.5,
                  (slow_bytes, round(slow_total, 2)))
        finally:
            slow.close()

        print("== SIGTERM shutdown, audit throttle and token secrecy")
        proc.send_signal(signal.SIGTERM)
        exit_code = proc.wait(timeout=5.0)
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)

        pid_gone = False
        try:
            os.kill(proc.pid, 0)
        except OSError as exc:
            pid_gone = exc.errno == errno.ESRCH

        port_closed = False
        try:
            after = socket.create_connection(("127.0.0.1", port), timeout=0.5)
            after.close()
        except OSError:
            port_closed = True

        proc_done = proc
        proc = None
        check("SIGTERM ends cua --http with 143 and leaves nothing running or listening",
              exit_code == 143 and pid_gone and port_closed,
              (exit_code, pid_gone, port_closed, proc_done.pid))

        # The audit log: refusals counted into a line or two, never a line apiece.
        audit_file = os.path.join(state_dir, "audit.jsonl")
        audit_records = []
        if os.path.isfile(audit_file):
            with open(audit_file, "r", encoding="utf-8") as fh:
                for line in fh:
                    if line.strip():
                        audit_records.append(json.loads(line))
        refused = [r for r in audit_records if r.get("event") == "http_refused"]
        counted = {}
        for record in refused:
            for why, count in (record.get("counts") or {}).items():
                counted[why] = counted.get(why, 0) + count
        check("refusals are two audit lines at most (the first, and what was counted when it stopped), "
              "with a count per reason and nothing else",
              1 <= len(refused) <= 2 and all(set(r) == {"event", "counts", "ts"} for r in refused)
              and len(counted) >= 5 and all(isinstance(n, int) and n > 0 for n in counted.values()),
              refused)

        # Check token appears ONLY in <state>/http-token and nowhere in server stdout/stderr.
        token_b = token.encode("ascii")
        token_upper_b = token.upper().encode("ascii")
        leaked_files = []
        for dirpath, _, filenames in os.walk(work):
            for fname in filenames:
                full = os.path.join(dirpath, fname)
                if os.path.abspath(full) == os.path.abspath(token_file):
                    continue
                if os.path.islink(full):
                    continue
                with open(full, "rb") as fh:
                    content = fh.read()
                if token_b in content or token_upper_b in content:
                    leaked_files.append(full)

        combined_out = b"".join(out_lines) + b"".join(err_lines)
        output_clean = token_b not in combined_out and token_upper_b not in combined_out
        check("the token appears in no file under the scratch folder except http-token, and in no server output",
              not leaked_files and output_clean,
              (leaked_files, combined_out.decode("utf-8", "replace")[-200:]))

        run_place_checks(cua, env, work, state_dir, token, args.wide)

    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3)
        shutil.rmtree(work, ignore_errors=True)

    if failures:
        print("\n%d check(s) failed: %s" % (len(failures), ", ".join(failures)))
        return 1
    print("\nall checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
