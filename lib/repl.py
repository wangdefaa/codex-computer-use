"""Client for the signed `node_repl` runtime that Codex ships.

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
