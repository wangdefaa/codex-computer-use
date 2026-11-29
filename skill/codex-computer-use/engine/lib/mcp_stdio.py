"""Minimal MCP stdio transport (newline-delimited JSON-RPC 2.0).

Implements just enough of the Model Context Protocol to be a well-behaved
server for any host: initialize, tools/list, tools/call, ping and cancellations.

Incoming messages are dispatched on a worker thread, so a slow handler does not
hold up the reader.
"""

import json
import queue
import sys
import threading
import traceback

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL = "2025-06-18"


class StdioServer(object):
    def __init__(self, name, version, instructions=None, log=None):
        self.name = name
        self.version = version
        self.instructions = instructions
        self._log = log or (lambda *_: None)
        self._out_lock = threading.Lock()
        self._queue = queue.Queue()
        self._protocol = DEFAULT_PROTOCOL
        self.handlers = {}

    # -- output ------------------------------------------------------------

    def _write(self, message):
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
        with self._out_lock:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()

    # -- input -------------------------------------------------------------

    def _read_loop(self):
        stream = sys.stdin.buffer
        for raw in iter(stream.readline, b""):
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                self._log("dropping non-JSON line from client")
                continue
            if not isinstance(message, dict):
                continue

            if "method" not in message:
                continue  # a response: this server asks its client nothing

            self._queue.put(message)
        # The sentinel queues behind every request already read, so a client
        # that closes stdin right after writing still gets its answers.
        self._queue.put(None)

    def _worker(self):
        while True:
            message = self._queue.get()
            if message is None:
                return
            method = message.get("method")
            if method and not method.startswith("notifications/"):
                self._answer(message, method)

    def _answer(self, message, method):
        is_notification = "id" not in message
        try:
            result = self.dispatch(method, message.get("params") or {})
        except Exception as exc:
            self._log("handler error for %s: %s" % (method, exc))
            if not is_notification:
                self._write({"jsonrpc": "2.0", "id": message["id"],
                             "error": {"code": -32603, "message": str(exc),
                                       "data": {"traceback": traceback.format_exc()[-1200:]}}})
            return
        if not is_notification:
            self._write({"jsonrpc": "2.0", "id": message["id"],
                         "result": {} if result is None else result})

    # -- dispatch ----------------------------------------------------------

    def dispatch(self, method, params):
        handler = self.handlers.get(method)
        if handler is not None:
            return handler(params)
        if method == "ping":
            return {}
        if method == "initialize":
            return self._initialize(params)
        if method in ("resources/list", "prompts/list"):
            # Advertised capabilities do not include these; answer empty anyway.
            return {"resources": []} if method.startswith("resources") else {"prompts": []}
        raise ValueError("method not found: %s" % method)

    def _initialize(self, params):
        requested = params.get("protocolVersion")
        self._protocol = requested if requested in PROTOCOL_VERSIONS else DEFAULT_PROTOCOL
        return {
            "protocolVersion": self._protocol,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": self.name, "version": self.version},
            "instructions": self.instructions,
        }

    def run(self):
        reader = threading.Thread(target=self._read_loop, daemon=True)
        reader.start()
        worker = threading.Thread(target=self._worker, daemon=True)
        worker.start()
        reader.join()
        worker.join(timeout=5)
        return 0
