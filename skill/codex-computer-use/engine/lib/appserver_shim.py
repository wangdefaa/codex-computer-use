#!/usr/bin/env python3
"""Minimal stand-in for `codex app-server --listen stdio://`.

Why this exists
---------------
`SkyComputerUseService` spawns `<codex> app-server --listen stdio://` and speaks
line-delimited JSON-RPC to it. With no resolvable `codex` the child dies and
every request fails with `-10005 codex app-server exited before returning a
response`. The real binary is ~314 MB and only ever gets asked six things, so a
small shim can replace it and the whole Codex desktop app becomes optional.

Observed surface (captured with a logging proxy in front of the real binary):

    initialize                -> {userAgent, codexHome, platformFamily, platformOs}
    initialized               (notification, no reply)
    getAuthStatus             -> {authMethod, authToken, requiresOpenaiAuth}
    account/read              -> {account, requiresOpenaiAuth, workspaceRouting}
    configRequirements/read   -> {requirements}
    config/read               -> {config, origins}

Credentials
-----------
This shim holds no code that reads your credentials. It answers `getAuthStatus`
with an empty token, which is a response the real server also produces (it
returns `authToken: null` whenever the caller does not ask for the token), and
`account/read` with no account.

Payloads are never logged. `CUA_SHIM_DEBUG=1` logs method names only.
"""

import json
import os
import sys
import time

CLIENT_VERSION = "26.1119.1002056"
USER_AGENT = ("codex-computer-use/0.158.0-alpha.2.1 (Mac OS 27.0.0; arm64) "
              "dumb (codex-computer-use; %s)" % CLIENT_VERSION)

DEBUG = os.environ.get("CUA_SHIM_DEBUG") == "1"
AUTH_METHOD = "none"
CODE_HOME = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")

# Method-name-only evidence that this shim (not the real CLI) served the service.
# Never records params or results. Disable with CUA_SHIM_TRACE=0.
TRACE = os.environ.get("CUA_SHIM_TRACE", "1") != "0"
TRACE_MAX_BYTES = 64 * 1024


def trace_path():
    state = os.environ.get("CUA_MCP_STATE_DIR")
    if not state:
        # config.HOME_DIR, spelled out: the shim imports nothing of this project.
        state = os.path.join(os.path.expanduser("~"), ".codex-computer-use")
    return os.path.join(state, "appserver-shim.log")


def trace(method):
    if not TRACE:
        return
    path = trace_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if os.path.exists(path) and os.path.getsize(path) > TRACE_MAX_BYTES:
            os.replace(path, path + ".1")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("%s pid=%d %s\n"
                     % (time.strftime("%Y-%m-%dT%H:%M:%S"), os.getpid(), method))
    except OSError:
        pass


def debug(*parts):
    if DEBUG:
        print("[codex-appserver-shim]", *parts, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------
# auth
# --------------------------------------------------------------------------

def auth_status(params):
    return {"authMethod": AUTH_METHOD, "authToken": None, "requiresOpenaiAuth": True}


# --------------------------------------------------------------------------
# handlers
# --------------------------------------------------------------------------

def handle_initialize(params):
    return {
        "userAgent": USER_AGENT,
        "codexHome": CODE_HOME,
        "platformFamily": "unix",
        "platformOs": "darwin" if sys.platform == "darwin" else sys.platform,
    }


def handle_account_read(params):
    """`account: null` means "no account", which is the honest answer here."""
    return {"account": None, "requiresOpenaiAuth": True, "workspaceRouting": None}


def handle_config_requirements(params):
    # `null` means "no managed/organisation requirements", i.e. no restrictions.
    return {"requirements": None}


def handle_config_read(params):
    """Return a config shape built from the user's own config.toml.

    The real endpoint returns a fully populated struct (~150 keys) plus an
    `origins` map. We return only what a caller could plausibly need for policy
    plus the layers we can parse locally, and let optional fields default.
    """
    from . import config as cfg  # local import: keeps the shim importable alone
    data = cfg.read_toml(os.path.join(CODE_HOME, "config.toml"))
    doc = {
        "model": data.get("model"),
        "model_provider": data.get("model_provider"),
        "approval_policy": data.get("approval_policy"),
        "approvals_reviewer": data.get("approvals_reviewer"),
        "sandbox_mode": data.get("sandbox_mode"),
        "model_context_window": data.get("model_context_window"),
        "model_auto_compact_token_limit": data.get("model_auto_compact_token_limit"),
        "model_reasoning_effort": data.get("model_reasoning_effort"),
        "service_tier": data.get("service_tier"),
        "computer_use": data.get("computer_use"),
        "browser_use": data.get("browser_use"),
        "plugins": data.get("plugins") or {},
        "features": data.get("features") or {},
        "mcp_servers": data.get("mcp_servers") or {},
        "projects": data.get("projects") or {},
        "desktop": data.get("desktop") or None,
        "tui": data.get("tui") or None,
    }
    return {"config": doc, "origins": {}}


HANDLERS = {
    "initialize": handle_initialize,
    "getAuthStatus": auth_status,
    "account/read": handle_account_read,
    "configRequirements/read": handle_config_requirements,
    "config/read": handle_config_read,
}


# --------------------------------------------------------------------------
# transport
# --------------------------------------------------------------------------

def emit(payload):
    sys.stdout.write(json.dumps(payload, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def notification(method, params):
    emit({"method": method, "params": params, "emittedAtMs": int(time.time() * 1000)})


def emit_startup_notifications():
    """Mirror the notifications the real app-server pushes unprompted."""
    notification("remoteControl/status/changed", {
        "status": "disabled",
        "serverName": os.uname().nodename,
        "installationId": None,
        "environmentId": None,
    })


def emit_account_notification():
    notification("account/updated", {"authMode": AUTH_METHOD, "planType": None})


def main(argv):
    # The service spawns us exactly like the real CLI.
    if len(argv) < 2 or argv[1] != "app-server":
        print("codex-appserver-shim: only `app-server` is implemented", file=sys.stderr)
        return 2
    debug("started")
    for raw in sys.stdin.buffer:
        line = raw.strip()
        if not line:
            continue
        try:
            message = json.loads(line.decode("utf-8"))
        except ValueError:
            debug("ignoring unparseable line")
            continue
        if isinstance(message, dict):
            serve(message)
    debug("stdin closed, exiting")
    return 0


def serve(message):
    method, request_id = message.get("method"), message.get("id")
    if method == "initialized":
        emit_startup_notifications()
        emit_account_notification()
        return
    if method is None or request_id is None:
        return  # a response, or another notification: nothing to answer
    debug("request:", method)
    trace(method)
    emit(respond(method, request_id, message.get("params")))


def respond(method, request_id, params):
    handler = HANDLERS.get(method)
    if handler is None:
        return {"jsonrpc": "2.0", "id": request_id,
                "error": {"code": -32601, "message": "method not found: %s" % method}}
    try:
        result = handler(params)
    except Exception as exc:
        return {"jsonrpc": "2.0", "id": request_id,
                "error": {"code": -32603, "message": "%s: %s" % (type(exc).__name__, exc)}}
    # The real server emits account/updated just before answering account/read.
    if method == "account/read":
        emit_account_notification()
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


if __name__ == "__main__":
    # Started by the generated `codex` wrapper, perhaps from inside a signed app
    # bundle: leave no bytecode beside the sources.
    sys.dont_write_bytecode = True
    if __package__ in (None, ""):
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        __package__ = "lib"
    sys.exit(main(sys.argv))
