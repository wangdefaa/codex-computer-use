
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
