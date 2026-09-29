"""Chromium browser access through OpenAI's Chrome plugin extension host.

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
