#!/usr/bin/env python3
"""Codex Computer Use as a generic MCP server.

Exposes the Computer Use tool surface of OpenAI's `SkyComputerUseService` to any
MCP host — Claude Code, Cursor, Codex, or anything else that speaks MCP over
stdio — instead of only to the Codex desktop app.

Transport chain:

    MCP host  --stdio MCP-->  this server
                                  |  drives the `js` tool of
                                  v
                              node_repl   (OpenAI-signed, app-group entitled)
                                  |  node:net, length-prefixed JSON-RPC
                                  v
                      computeruse.sock -> SkyComputerUseService -> your Mac

See README.md for the trust model and the reason each hop is unavoidable.
"""

import argparse
import base64
import json
import os
import sys
import threading
import time
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from lib import config, guard, policy as policy_mod, vendor_fetch
from lib.mcp_stdio import StdioServer
from lib.repl import NodeRepl, ReplError

VERSION = config.VERSION

LIST_APPS = "ComputerUseIPCListAppsRequest"
GET_SKYSHOT = "ComputerUseIPCAppGetSkyshotRequest"
PERFORM_ACTION = "ComputerUseIPCAppPerformActionRequest"

INSTRUCTIONS = """\
Computer Use drives real macOS apps through the accessibility tree and screenshots.

Workflow:
  1. Call get_app_state(app) before touching an app. It starts a session if needed
     and returns the app's accessibility tree (and a screenshot).
  2. Act with click / type_text / paste / press_key / scroll / drag / set_value /
     select_text / perform_secondary_action, passing the same `app`.
  3. Call get_app_state(app) again before deciding the next step, so element
     indices are re-derived from fresh state instead of being reused stale.

Notes:
  - `app` accepts a display name, a bundle identifier, or a full app path.
  - Prefer element_index-based actions over raw coordinates.
  - get_app_state returns an accessibility diff by default; pass
    disable_diff=true for a full tree.
  - press_key and type_text target the given app, so they cannot fire global
    shortcuts.
  - Every app is checked against the service's policy and this server's local
    policy before anything is driven.
"""

MOUSE_BUTTONS = {"left": 0, "l": 0, "right": 1, "r": 1, "middle": 2, "m": 2}
DIRECTIONS = {"up": "up", "u": "up", "down": "down", "d": "down",
              "left": "left", "l": "left", "right": "right", "r": "right"}
SELECTIONS = ("text", "cursor_before", "cursor_after")
# The service requires an explicit paste format and rejects anything else.
PASTE_FORMATS = ("text", "md", "html")


def _prop(kind, description=None, **extra):
    """One JSON-schema property."""
    prop = dict({"type": kind}, **extra)
    if description:
        prop["description"] = description
    return prop


def _tool(name, description, properties=None, required=None, read_only=False):
    schema = {"type": "object", "properties": properties or {}}
    if required:
        schema["required"] = required
    schema["additionalProperties"] = False
    return {"name": name, "description": description, "inputSchema": schema,
            "annotations": {"readOnlyHint": read_only, "destructiveHint": False,
                            "idempotentHint": read_only, "openWorldHint": False}}


def _app_tool(name, description, properties, required=(), read_only=False):
    """A tool scoped to one app: `app` always comes first and is always required."""
    properties = dict({"app": _prop("string", "App name or bundle identifier")}, **properties)
    return _tool(name, description, properties, ["app"] + list(required), read_only)


TOOLS = [
    _tool("list_apps",
          "List apps on this Mac: currently running apps plus those used in "
          "the last 14 days, with usage counts.", read_only=True),
    _app_tool("get_app_state",
              "Start an app use session if needed, then return the app's key window "
              "state: accessibility tree plus a screenshot. Must be called once per "
              "assistant turn before interacting with the app.",
              {"app": _prop("string", "App name, full app path, or unambiguous bundle identifier"),
               "disable_diff": _prop("boolean", "Return the full accessibility tree instead of a diff")},
              read_only=True),
    _app_tool("click", "Click an element by index or by pixel coordinates from a screenshot.",
              {"element_index": _prop("string", "Element index to click"),
               "x": _prop("number", "X coordinate in screenshot pixels"),
               "y": _prop("number", "Y coordinate in screenshot pixels"),
               "click_count": _prop("integer", "Number of clicks. Defaults to 1"),
               "mouse_button": _prop("string", "Mouse button. Defaults to left",
                                     enum=["left", "right", "middle"])}),
    _app_tool("type_text", "Type literal text using keyboard input. Newlines press Return.",
              {"text": _prop("string", "Literal text to type")}, ["text"]),
    _app_tool("paste",
              "Insert text through the clipboard instead of typing it: much faster and "
              "more reliable for long or structured content. Requires a focused editable "
              "element that handles Command-V. `format` decides how the payload is "
              "interpreted: text is inserted verbatim, html is rendered as rich text, md "
              "is rendered as Markdown. The service swaps the clipboard for the duration "
              "of the paste and restores it afterwards.",
              {"text": _prop("string", "Text, HTML, or Markdown to paste, per format"),
               "format": _prop("string", "How to interpret text. Defaults to text",
                               enum=list(PASTE_FORMATS))},
              ["text"]),
    _app_tool("press_key",
              "Press a key or key combination on the keyboard, using xdotool syntax. "
              'Examples: "a", "Return", "Tab", "super+c", "Up", "KP_0".',
              {"key": _prop("string", "Key or key combination")}, ["key"]),
    _app_tool("scroll", "Scroll an element in a direction by a number of pages.",
              {"element_index": _prop("string", "Element index to scroll"),
               "direction": _prop("string", enum=["up", "down", "left", "right"]),
               "pages": _prop("number", "Pages to scroll. Defaults to 1")},
              ["element_index", "direction"]),
    _app_tool("drag", "Drag from one point to another using pixel coordinates.",
              {key: _prop("number") for key in ("from_x", "from_y", "to_x", "to_y")},
              ["from_x", "from_y", "to_x", "to_y"]),
    _app_tool("set_value", "Set the value of a settable accessibility element.",
              {"element_index": _prop("string", "Element index"),
               "value": _prop("string", "Value to assign")},
              ["element_index", "value"]),
    _app_tool("select_text",
              "Select text inside a text element, or place the caret before/after it. "
              "Use prefix/suffix to disambiguate repeated matches.",
              {"element_index": _prop("string", "Text element index"),
               "text": _prop("string", "Target text as shown in the tree"),
               "prefix": _prop("string"), "suffix": _prop("string"),
               "selection": _prop("string", "Defaults to text", enum=list(SELECTIONS))},
              ["element_index", "text"]),
    _app_tool("perform_secondary_action",
              "Invoke a secondary accessibility action exposed by an element, such as "
              "expanding a disclosure row or showing a menu. The action name must come "
              "from the accessibility tree; do not guess.",
              {"element_index": _prop("string", "Element index"),
               "action": _prop("string", "Secondary accessibility action name")},
              ["element_index", "action"]),
    _tool("computer_use_status",
          "Report bridge health: service socket, Codex app, node_repl, policy mode.",
          read_only=True),
]


class ComputerUseServer(StdioServer):
    def __init__(self, screenshots=None, log=None):
        super(ComputerUseServer, self).__init__(
            "codex-computer-use", VERSION, instructions=INSTRUCTIONS, log=log)
        self._log = log or (lambda *_: None)
        self.policy = config.load_policy()
        if screenshots:
            self.policy["screenshots"] = screenshots
        self.repl = None
        self._repl_lock = threading.Lock()
        self.handlers = {
            "tools/list": lambda params: {"tools": TOOLS},
            "tools/call": self.handle_tool_call,
        }

    # -- infrastructure ----------------------------------------------------

    def bridge(self):
        """Lazily bring up the service and the node_repl bridge.

        `ping` succeeds even when the service cannot start its own app-server, so
        a listening socket is not proof of a working service. We therefore probe
        with a real request and, on `-10005`, restart the service ourselves with
        a `codex` CLI on its PATH. That is what removes the Codex desktop app
        from the requirement list.
        """
        with self._repl_lock:
            if self.repl is not None and self.repl.alive():
                return self.repl
            if self.repl is not None:
                self.repl.close()
                self.repl = None
            ok, detail = guard.ensure_socket(log=self._log)
            if not ok:
                raise RuntimeError(detail)
            self._log(detail)
            self.repl = NodeRepl(log=self._log).start()
            if not self._service_healthy():
                self._heal_service()
            return self.repl

    def _service_healthy(self):
        """True when the service can reach its app-server."""
        try:
            reply = self.repl.request(LIST_APPS, {}, timeout=60.0)
        except Exception as exc:
            self._log("health probe raised: %s" % exc)
            return False
        if reply.get("ok"):
            return True
        self._log("service health probe failed: %s" % reply.get("error"))
        return False

    def _heal_service(self):
        """Restart the service with a codex CLI on PATH and rebuild the bridge."""
        if guard.codex_app_running():
            raise RuntimeError(
                "Computer Use service cannot reach its app-server, and the Codex "
                "desktop app owns the running instance.\n"
                "  Restart Codex, or quit it so this server can manage the service."
            )
        backend = guard.appserver_backend()
        if backend == "codex" and not config.find_codex_cli():
            raise RuntimeError(
                "Computer Use service cannot start its app-server: CUA_APPSERVER=codex "
                "was requested but no real `codex` CLI was found.\n"
                "  Unset CUA_APPSERVER to use the bundled shim instead."
            )
        self._log("restarting Computer Use service (app-server backend: %s)" % backend)
        ok, detail = guard.restart_service(log=self._log)
        if not ok:
            raise RuntimeError("Computer Use service restart failed: %s" % detail)
        self.repl.close()
        self.repl = NodeRepl(log=self._log).start()
        if not self._service_healthy():
            raise RuntimeError(
                "Computer Use service still cannot reach its app-server after a "
                "restart. See %s for the service's own output."
                % os.path.join(config.state_dir(), "service.log")
            )
        self._log("service recovered: %s" % detail)

    def reset_bridge(self):
        with self._repl_lock:
            if self.repl is not None:
                self.repl.close()
            self.repl = None

    def call(self, request_type, payload, timeout=120.0):
        """Send a service request, restarting the bridge once on transport loss."""
        for attempt in (0, 1):
            repl = self.bridge()
            reply = repl.request(request_type, payload, timeout=timeout)
            if reply.get("ok"):
                return reply.get("result")
            if reply.get("kind") == "transport" and attempt == 0:
                self._log("transport failure, restarting bridge: %s" % reply.get("error"))
                self.reset_bridge()
                continue
            raise RuntimeError(reply.get("error") or json.dumps(reply))
        raise RuntimeError("unreachable")

    # -- policy ------------------------------------------------------------

    def elicit(self, message, schema):
        """Ask the client; only handed to the policy when it supports elicitation."""
        result = self.request("elicitation/create",
                              {"message": message, "requestedSchema": schema}, timeout=300.0)
        return result if isinstance(result, dict) else None

    def authorised_app(self, app):
        if not isinstance(app, str) or not app.strip():
            raise ValueError("app is required")
        app = app.strip()
        target = policy_mod.resolve_target(self.bridge(), app)
        elicitation = self.elicit if self.supports_elicitation() else None
        resolved = policy_mod.authorize(self.policy, target, app, elicitation=elicitation)
        config.audit(self.policy, {
            "event": "app_authorised",
            "app": target["bundle_id"],
            "display_name": target["display_name"],
            "risk": target["risk"],
        })
        return resolved, target

    # -- tools -------------------------------------------------------------

    def handle_tool_call(self, params):
        name = params.get("name")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            return self._error("arguments must be an object")
        try:
            if name == "computer_use_status":
                return self._text(json.dumps(self.status(), indent=2))
            handler = getattr(self, "tool_" + name, None)
            if handler is None:
                return self._error("unknown tool: %s" % name)
            return handler(args)
        except (policy_mod.Denied, RuntimeError, ReplError, ValueError) as exc:
            self._audit_denied(name, args, str(exc))
            return self._error(str(exc))
        except Exception as exc:  # pragma: no cover - defensive
            self._log("unexpected failure in %s: %r" % (name, exc))
            self._audit_denied(name, args, repr(exc))
            return self._error("Computer Use failed: %s" % exc)

    def tool_list_apps(self, args):
        result = self.call(LIST_APPS, {}, timeout=90.0)
        apps = []
        for item in result or []:
            apps.append({
                "id": item.get("bundleIdentifier") or item.get("displayName") or "unknown",
                "displayName": item.get("displayName"),
                "appPath": item.get("appPath"),
                "isRunning": item.get("isRunning"),
                "isFrontmost": item.get("isFrontmost"),
                "lastUsedDate": item.get("lastUsedDate"),
                "useCount": item.get("useCount"),
            })
        return self._text(json.dumps(apps, indent=2, ensure_ascii=False))

    def tool_get_app_state(self, args):
        app, target = self.authorised_app(args.get("app"))
        payload = {"app": app}
        if args.get("disable_diff") is not None:
            payload["disableDiff"] = bool(args["disable_diff"])
        result = self.call(GET_SKYSHOT, payload, timeout=180.0)
        return self._render_state(target, result)

    def tool_click(self, args):
        app, target = self.authorised_app(args.get("app"))
        action = {"click": {
            "at": self._at(args),
            "clickCount": int(args.get("click_count") or 1),
            "mouseButton": self._mouse_button(args.get("mouse_button")),
        }}
        return self._action(app, target, action, "click")

    def tool_type_text(self, args):
        app, target = self.authorised_app(args.get("app"))
        if "text" not in args:
            raise ValueError("text is required")
        return self._action(app, target, {"type": {"_0": str(args["text"])}}, "type_text")

    def tool_paste(self, args):
        app, target = self.authorised_app(args.get("app"))
        if "text" not in args:
            raise ValueError("text is required")
        fmt = str(args.get("format") or "text").lower()
        if fmt not in PASTE_FORMATS:
            raise ValueError("format must be text, md, or html")
        action = {"paste": {"text": str(args["text"]), "format": fmt}}
        return self._action(app, target, action, "paste")

    def tool_press_key(self, args):
        app, target = self.authorised_app(args.get("app"))
        key = str(args.get("key") or "")
        if not key.strip():
            raise ValueError("key is required")
        return self._action(app, target, {"pressKey": {"_0": key}}, "press_key")

    def tool_scroll(self, args):
        app, target = self.authorised_app(args.get("app"))
        direction = DIRECTIONS.get(str(args.get("direction") or "").lower())
        if not direction:
            raise ValueError("direction must be up, down, left, or right")
        pages = args.get("pages")
        pages = 1.0 if pages is None else float(pages)
        if pages <= 0:
            raise ValueError("pages must be > 0")
        action = {"scroll": {"at": self._at(args), "direction": direction, "pages": pages}}
        return self._action(app, target, action, "scroll")

    def tool_drag(self, args):
        app, target = self.authorised_app(args.get("app"))
        for key in ("from_x", "from_y", "to_x", "to_y"):
            if not _is_number(args.get(key)):
                raise ValueError("%s must be a finite number" % key)
        action = {"drag": {"from": [float(args["from_x"]), float(args["from_y"])],
                           "to": [float(args["to_x"]), float(args["to_y"])]}}
        return self._action(app, target, action, "drag")

    def tool_set_value(self, args):
        app, target = self.authorised_app(args.get("app"))
        return self._action(app, target, {"setValue": {
            "elementID": self._element_id(args),
            "value": str(args.get("value", "")),
        }}, "set_value")

    def tool_select_text(self, args):
        app, target = self.authorised_app(args.get("app"))
        selection = str(args.get("selection") or "text")
        if selection not in SELECTIONS:
            raise ValueError("selection must be text, cursor_before, or cursor_after")
        action = {"selectText": {
            "elementID": self._element_id(args),
            "text": str(args.get("text", "")),
            "selection": selection,
        }}
        if args.get("prefix") is not None:
            action["selectText"]["prefix"] = str(args["prefix"])
        if args.get("suffix") is not None:
            action["selectText"]["suffix"] = str(args["suffix"])
        return self._action(app, target, action, "select_text")

    def tool_perform_secondary_action(self, args):
        app, target = self.authorised_app(args.get("app"))
        action_name = str(args.get("action") or "")
        if not action_name.strip():
            raise ValueError("action is required")
        return self._action(app, target, {"performSecondaryAction": {
            "action": action_name,
            "elementID": self._element_id(args),
        }}, "perform_secondary_action")

    # -- helpers -----------------------------------------------------------

    def _action(self, app, target, action, tool_name):
        payload = {"app": app, "action": action}
        try:
            self.call(PERFORM_ACTION, payload, timeout=180.0)
        except RuntimeError as exc:
            if not _needs_session(str(exc)):
                raise
            self._log("no active session; opening one for %s" % target["bundle_id"])
            self.call(GET_SKYSHOT, {"app": app}, timeout=180.0)
            self.call(PERFORM_ACTION, payload, timeout=180.0)
        config.audit(self.policy, {
            "event": "action",
            "tool": tool_name,
            "app": target["bundle_id"],
            "arguments": _redact(tool_name, action),
        })
        return self._text(json.dumps({"ok": True, "tool": tool_name,
                                      "app": target["bundle_id"]}))

    @staticmethod
    def _at(args):
        index = args.get("element_index")
        if index is not None and str(index) != "":
            return {"elementID": {"_0": str(index)}}
        if _is_number(args.get("x")) and _is_number(args.get("y")):
            return {"coordinate": {"_0": [float(args["x"]), float(args["y"])]}}
        raise ValueError("element_index, or both x and y, is required")

    @staticmethod
    def _element_id(args):
        index = args.get("element_index")
        if index is None or str(index) == "":
            raise ValueError("element_index is required")
        return str(index)

    @staticmethod
    def _mouse_button(value):
        if value is None:
            return 0
        if isinstance(value, int) and value in (0, 1, 2):
            return value
        button = MOUSE_BUTTONS.get(str(value).lower())
        if button is None:
            raise ValueError("mouse_button must be left, right, middle, l, r, or m")
        return button

    def _render_state(self, target, result):
        if not isinstance(result, dict):
            raise RuntimeError("service returned no app state")
        skyshot = result.get("skyshot")
        if not isinstance(skyshot, dict):
            raise RuntimeError("service returned no skyshot for %s" % target["bundle_id"])
        text = skyshot.get("text")
        if not isinstance(text, str):
            raise RuntimeError("service returned no accessibility text")
        instructions = skyshot.get("appSpecificInstructions")
        if isinstance(instructions, str) and instructions.strip():
            text = ("<app_specific_instructions>\n%s\n</app_specific_instructions>\n%s"
                    % (instructions, text))

        blocks = [{"type": "text", "text": text}]
        mode = policy_mod.screenshot_mode(self.policy, target)
        shot = skyshot.get("screenshot") or {}
        url = shot.get("url") if isinstance(shot, dict) else None
        if mode in ("image", "both") and isinstance(url, str) and url:
            try:
                raw, mime = _read_image(url)
                blocks.append({"type": "image", "data": raw, "mimeType": mime})
            except Exception as exc:
                self._log("screenshot unavailable: %s" % exc)
                blocks.append({"type": "text",
                               "text": "[screenshot unavailable: %s]" % exc})
        elif mode == "text" and isinstance(url, str) and url:
            blocks.append({"type": "text", "text": "[screenshot: %s]" % url})
        return {"content": blocks}

    def _text(self, text):
        return {"content": [{"type": "text", "text": text}]}

    def _error(self, message):
        return {"content": [{"type": "text", "text": message}], "isError": True}

    def _audit_denied(self, tool, args, reason):
        config.audit(self.policy, {
            "event": "refused",
            "tool": tool,
            "app": (args or {}).get("app"),
            "reason": reason,
        })

    def status(self):
        # Probe first: bringing the service up is the whole point of the status
        # command, so the environment report then shows the post-start truth.
        probe = self._probe_bridge()
        info = _environment_report(self.policy)
        info.update(probe)
        return info

    def _probe_bridge(self):
        try:
            repl = self.bridge()
            return {"bridge": "running", "bridgeState": repl.ping(),
                    "appServerReachable": self._service_healthy()}
        except Exception as exc:
            return {"bridge": "unavailable: %s" % exc}


def _environment_report(policy):
    """The static half of computer_use_status: components, backend, policy."""
    vendor = config.vendor_dir()
    info = {
        "version": VERSION,
        "socket": config.socket_path(),
        "socketConnectable": guard.socket_connectable(),
        "servicePids": guard.service_pids(),
        "codexCli": config.find_codex_cli() or "(not found - not needed with the shim)",
        "appServerBackend": guard.appserver_backend(),
        "appServerAuthMode": os.environ.get("CUA_SHIM_AUTH", "unauthenticated"),
        "codexApp": config.codex_app() or "(not found)",
        "codexAppRunning": guard.codex_app_running(),
        "codexAppRequired": False,
        "cuaServiceApp": config.cua_service_app(),
        "vendorDir": vendor or "(none - using installed Codex components)",
        "vendorCandidates": [e["path"] for e in config.vendor_report() if e["usable"]],
        "vendorHome": config.VENDOR_HOME_TREE,
        "launchAgent": guard.agent_plist_path() if guard.agent_installed() else "(not installed)",
        "launchAgentLoaded": guard.agent_loaded(),
        "nodeRepl": config.node_repl_command()[0],
        "policyMode": policy["mode"],
        "policyPath": config.policy_path(),
        "screenshots": policy["screenshots"],
    }
    if not vendor:
        info["vendorHint"] = guard.fetch_vendor_hint()
    return info


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


# The service refuses actions until a state read has opened a session. It words
# this differently depending on the build (-10011 noActiveSession, or a message
# telling the caller to run get_app_state first), so match both.
_SESSION_HINTS = ("noactivesession", "-10011", "is not active for",
                  "must call `get_app_state`", "call get_app_state")


def _needs_session(message):
    lowered = (message or "").lower()
    return any(hint in lowered for hint in _SESSION_HINTS)


def _redact(tool_name, action):
    if tool_name in ("type_text", "paste", "set_value", "select_text"):
        body = json.dumps(action)
        return {"redacted": True, "length": len(body)}
    return action


def _read_image(url):
    """Fetch a skyshot and return (base64, mimeType).

    The service currently hands back JFIF/JPEG despite the `.png` naming, so the
    media type is sniffed from the payload rather than assumed.
    """
    if url.startswith("file://"):
        path = urllib.request.url2pathname(urllib.parse.urlparse(url).path)
        with open(path, "rb") as fh:
            payload = fh.read()
    elif url.startswith("data:"):
        header, _, encoded = url.partition(",")
        mime = header[5:].split(";", 1)[0] or "image/png"
        return encoded, mime
    else:
        with urllib.request.urlopen(url, timeout=30) as resp:  # noqa: S310 - service-provided URL
            payload = resp.read()
            mime = (resp.headers.get("Content-Type") or "").split(";", 1)[0]
        if mime.startswith("image/"):
            return base64.b64encode(payload).decode("ascii"), mime
    return base64.b64encode(payload).decode("ascii"), _sniff_mime(payload)


def _sniff_mime(payload):
    if payload.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if payload.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if payload.startswith(b"RIFF") and payload[8:12] == b"WEBP":
        return "image/webp"
    if payload.startswith(b"GIF8"):
        return "image/gif"
    return "image/png"


# --------------------------------------------------------------------------
# command line
# --------------------------------------------------------------------------

def _log(*parts):
    print("[codex-computer-use]", *parts, file=sys.stderr, flush=True)


def _cli_call(args):
    """One-shot tool invocation for agents that can only run shell commands.

    The MCP result is printed as JSON. Image blocks are spilled to files and
    replaced by their path, because a base64 screenshot is useless on a TTY and
    wasteful in a transcript.
    """
    tool_args, problem = _cli_arguments(args)
    if problem:
        print("error: %s" % problem, file=sys.stderr)
        return 2
    server = ComputerUseServer(screenshots=args.screenshots, log=_log)
    result = server.handle_tool_call({"name": args.call, "arguments": tool_args})
    content = [_spill_image(block, args.call) if block.get("type") == "image" else block
               for block in result.get("content") or []]
    payload = {"tool": args.call, "isError": bool(result.get("isError")), "content": content}
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 1 if payload["isError"] else 0


def _cli_arguments(args):
    """(tool arguments, None), or (None, what is wrong with the invocation)."""
    raw = args.json
    if raw is None or raw == "-":
        raw = sys.stdin.read() if not sys.stdin.isatty() else ""
    raw = (raw or "").strip()
    try:
        tool_args = json.loads(raw) if raw else {}
    except ValueError as exc:
        return None, "--json is not valid JSON: %s" % exc
    if not isinstance(tool_args, dict):
        return None, "--json must be a JSON object"
    known = {t["name"] for t in TOOLS}
    if args.call not in known:
        return None, "unknown tool %r. Known: %s" % (args.call, ", ".join(sorted(known)))
    return tool_args, None


_IMAGE_EXTENSIONS = {"image/jpeg": ".jpg", "image/png": ".png",
                     "image/webp": ".webp", "image/gif": ".gif"}


def _spill_image(block, tool):
    """Write an image block under the state dir; return a block that points at it."""
    try:
        shots_dir = os.path.join(config.state_dir(), "screenshots")
        os.makedirs(shots_dir, exist_ok=True)
        path = os.path.join(shots_dir, "%s-%s%s" % (
            tool, time.strftime("%Y%m%d-%H%M%S"),
            _IMAGE_EXTENSIONS.get(block.get("mimeType"), ".img")))
        with open(path, "wb") as fh:
            fh.write(base64.b64decode(block["data"]))
        return {"type": "image", "path": path, "mimeType": block.get("mimeType")}
    except Exception as exc:
        return {"type": "text", "text": "[screenshot could not be saved: %s]" % exc}


def _report(result):
    ok, detail = result
    print(detail)
    return 0 if ok else 1


def _yes_no(flag):
    return "yes" if flag else "no"


def _cmd_vendor(args):
    resolved = config.vendor_dir()
    print("resolved: %s" % (resolved or "(none - will fall back to installed Codex)"))
    print("")
    row = "%-6s %-8s %-10s %-6s %s"
    print(row % ("use", "service", "node_repl", "node", "path"))
    for entry in config.vendor_report():
        print(row % ("<-" if entry["path"] == resolved else "", _yes_no(entry["service"]),
                     _yes_no(entry["node_repl"]), _yes_no(entry["node"]), entry["path"]))
    if not resolved:
        print("")
        print(guard.fetch_vendor_hint())
    return 0


def _cmd_fetch_vendor(args):
    argv = []
    if args.fetch_vendor == "latest":
        argv.append("--latest")
    elif args.fetch_vendor != "verified":
        argv += ["--version", args.fetch_vendor]
    argv += [flag for flag, on in (("--force", args.force), ("--dry-run", args.dry_run)) if on]
    return vendor_fetch.main(argv, default_dest=config.VENDOR_HOME_TREE)


def _cmd_list_tools(args):
    print(json.dumps({
        "server": {"name": "codex-computer-use", "version": VERSION},
        "tools": [{"name": t["name"], "description": t["description"],
                   "inputSchema": t["inputSchema"]} for t in TOOLS],
    }, indent=2, ensure_ascii=False))
    return 0


def _cmd_preflight(args):
    info = guard.preflight(log=_log)
    for key, value in sorted(info.items()):
        if key != "node_repl_env":
            print("%-14s %s" % (key, value))
    return 0


def _cmd_status(args):
    server = ComputerUseServer(screenshots=args.screenshots, log=_log)
    print(json.dumps(server.status(), indent=2))
    return 0


# (flag, argparse options), in --help order.
_ARGUMENTS = [
    ("--screenshots", {"choices": ("image", "text", "both", "off"),
                       "help": "override the policy screenshot mode"}),
    ("--preflight", {"action": "store_true", "help": "check prerequisites and exit"}),
    ("--status", {"action": "store_true", "help": "print bridge status and exit"}),
    ("--install-agent", {"action": "store_true",
                         "help": "install/refresh the LaunchAgent that runs the service and exit"}),
    ("--remove-agent", {"action": "store_true",
                        "help": "remove the LaunchAgent from this user and exit"}),
    ("--install-vendor", {"nargs": "?", "const": config.VENDOR_HOME_TREE, "metavar": "DIR",
                          "help": "copy the macOS runtime (service + node_repl + node) into DIR "
                                  "(default ~/.codex-computer-use/vendor/macos) and exit"}),
    ("--fetch-vendor", {"nargs": "?", "const": "verified", "metavar": "VERSION",
                        "help": "download the macOS runtime from OpenAI's distribution feed "
                                "and exit (default: the project-verified build; pass "
                                "'latest', or an explicit version, to override)"}),
    ("--vendor-list", {"action": "store_true",
                       "help": "list the builds OpenAI's distribution feed offers and exit"}),
    ("--dry-run", {"action": "store_true",
                   "help": "with --fetch-vendor: resolve and print the plan without "
                           "downloading anything"}),
    ("--force", {"action": "store_true",
                 "help": "with --install-vendor / --fetch-vendor: replace an existing copy"}),
    ("--vendor", {"action": "store_true", "help": "show every vendor lookup location and exit"}),
    ("--list-tools", {"action": "store_true",
                      "help": "print the tool catalogue as JSON and exit (CLI mode)"}),
    ("--call", {"metavar": "TOOL",
                "help": "invoke one tool and print its MCP result as JSON (CLI mode). "
                        "Arguments come from --json or, if absent, from stdin."}),
    ("--json", {"metavar": "ARGS",
                "help": "JSON object of tool arguments for --call (use '-' to force stdin)"}),
]

# One-shot commands, checked in this order; the first flag that is set wins.
_COMMANDS = [
    ("remove_agent", lambda args: _report(guard.uninstall_agent(log=_log))),
    ("vendor", _cmd_vendor),
    ("vendor_list", lambda args: vendor_fetch.main(["--list"],
                                                    default_dest=config.VENDOR_HOME_TREE)),
    ("fetch_vendor", _cmd_fetch_vendor),
    ("install_vendor", lambda args: _report(
        guard.install_vendor(args.install_vendor, log=_log, force=args.force))),
    ("install_agent", lambda args: _report(guard.install_agent(log=_log))),
    ("list_tools", _cmd_list_tools),
    ("call", _cli_call),
    ("preflight", _cmd_preflight),
    ("status", _cmd_status),
]


def build_parser():
    parser = argparse.ArgumentParser(prog="codex-computer-use",
                                     description="Codex Computer Use as a generic MCP server")
    for flag, options in _ARGUMENTS:
        parser.add_argument(flag, **options)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    for flag, command in _COMMANDS:
        if getattr(args, flag):
            return command(args)
    server = ComputerUseServer(screenshots=args.screenshots, log=_log)
    _log("starting v%s (policy mode: %s, policy: %s)"
         % (VERSION, server.policy["mode"], config.policy_path()))
    return server.run()


if __name__ == "__main__":
    sys.exit(main())
