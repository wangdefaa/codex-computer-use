/*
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
