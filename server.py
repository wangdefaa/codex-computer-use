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
import plistlib
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from lib import browser as browser_mod
from lib import config, daemon, dialog, guard, policy as policy_mod, vendor_fetch
from lib.browser import BrowserError, HostClient
from lib.mcp_stdio import StdioServer
from lib.repl import NodeRepl, ReplError

VERSION = config.VERSION

LIST_APPS = "ComputerUseIPCListAppsRequest"
GET_SKYSHOT = "ComputerUseIPCAppGetSkyshotRequest"
PERFORM_ACTION = "ComputerUseIPCAppPerformActionRequest"
FRONTMOST_WINDOW = "ComputerUseIPCFrontmostWindowRequest"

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
  - type_text chooses between key presses and the clipboard by itself and reports
    which it used; a line break inside a value is shown as \\n in the tree.
  - Action tools take observe=true to return the resulting state with the action,
    instead of a separate get_app_state call.
  - An app is driven where it is: it need not be frontmost, and acting on it does
    not bring it forward. Call focus_app first for Electron and browser-based apps
    (in the background their tree and screenshot lag behind what an action did)
    and before a double-click or drag that is meant to select.
  - get_app_state launches an app that is not running, and that brings it forward.
  - Every app is checked against the service's policy and this server's local
    policy before anything is driven. Browser tools are checked per site:
    browser_status shows which sites may be read and which may be driven.
  - In "ask" mode a system dialog asks the user. While it is open every action is
    refused: wait for the user, and never try to answer the dialog yourself.
"""

MOUSE_BUTTONS = {"left": 0, "l": 0, "right": 1, "r": 1, "middle": 2, "m": 2}
DIRECTIONS = {"up": "up", "u": "up", "down": "down", "d": "down",
              "left": "left", "l": "left", "right": "right", "r": "right"}
SELECTIONS = ("text", "cursor_before", "cursor_after")
# The service requires an explicit paste format and rejects anything else.
PASTE_FORMATS = ("text", "md", "html")
# How type_text delivers its text; "auto" picks one of the other two.
TYPE_METHODS = ("auto", "keys", "paste")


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


def _action_tool(name, description, properties, required=()):
    """An app tool that acts on the UI: it also takes `observe`."""
    observe = _prop("boolean", "Also return the app's state after the action (an "
                               "accessibility diff, as get_app_state gives), which saves "
                               "calling get_app_state to look at the result")
    return _app_tool(name, description, dict(properties, observe=observe), required)


TOOLS = [
    _tool("list_apps",
          "List apps on this Mac: currently running apps plus those used in "
          "the last 14 days, with usage counts.", read_only=True),
    _app_tool("get_app_state",
              "Start an app use session if needed, then return the app's key window "
              "state: accessibility tree plus a screenshot. Must be called once per "
              "assistant turn before interacting with the app. Works on an app in the "
              "background and leaves it there; an app that is not running is launched, "
              "which brings it to the front.",
              {"app": _prop("string", "App name, full app path, or unambiguous bundle identifier"),
               "disable_diff": _prop("boolean", "Return the full accessibility tree instead of a diff")},
              read_only=True),
    _action_tool("click", "Click an element by index or by pixel coordinates from a screenshot.",
                 {"element_index": _prop("string", "Element index to click"),
                  "x": _prop("number", "X coordinate in screenshot pixels"),
                  "y": _prop("number", "Y coordinate in screenshot pixels"),
                  "click_count": _prop("integer", "Number of clicks. Defaults to 1"),
                  "mouse_button": _prop("string", "Mouse button. Defaults to left",
                                        enum=["left", "right", "middle"])}),
    _action_tool("type_text",
                 "Type literal text into the focused element. Newlines press Return. "
                 "`method` says how: keys sends key presses, which only produce characters "
                 "the current keyboard layout has (no CJK, emoji or accented letters) and "
                 "pass through any active input method; paste goes through the clipboard, "
                 "one paste per line; auto, the default, uses keys where they are reliable "
                 "and paste otherwise. The result names the method that was used.",
                 {"text": _prop("string", "Literal text to type"),
                  "method": _prop("string", "How to deliver the text. Defaults to auto",
                                  enum=list(TYPE_METHODS))},
                 ["text"]),
    _action_tool("paste",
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
    _action_tool("press_key",
                 "Press a key or key combination on the keyboard, using xdotool syntax. "
                 'Examples: "a", "Return", "Tab", "super+c", "Up", "KP_0".',
                 {"key": _prop("string", "Key or key combination")}, ["key"]),
    _action_tool("scroll", "Scroll an element in a direction by a number of pages.",
                 {"element_index": _prop("string", "Element index to scroll"),
                  "direction": _prop("string", enum=["up", "down", "left", "right"]),
                  "pages": _prop("number", "Pages to scroll. Defaults to 1")},
                 ["element_index", "direction"]),
    _action_tool("drag", "Drag from one point to another using pixel coordinates.",
                 {key: _prop("number") for key in ("from_x", "from_y", "to_x", "to_y")},
                 ["from_x", "from_y", "to_x", "to_y"]),
    _action_tool("set_value", "Set the value of a settable accessibility element.",
                 {"element_index": _prop("string", "Element index"),
                  "value": _prop("string", "Value to assign")},
                 ["element_index", "value"]),
    _action_tool("select_text",
                 "Select text inside a text element, or place the caret before/after it. "
                 "Use prefix/suffix to disambiguate repeated matches.",
                 {"element_index": _prop("string", "Text element index"),
                  "text": _prop("string", "Target text as shown in the tree"),
                  "prefix": _prop("string"), "suffix": _prop("string"),
                  "selection": _prop("string", "Defaults to text", enum=list(SELECTIONS))},
                 ["element_index", "text"]),
    _action_tool("perform_secondary_action",
                 "Invoke a secondary accessibility action exposed by an element, such as "
                 "expanding a disclosure row or showing a menu. The action name must come "
                 "from the accessibility tree; do not guess.",
                 {"element_index": _prop("string", "Element index"),
                  "action": _prop("string", "Secondary accessibility action name")},
                 ["element_index", "action"]),
    _tool("computer_use_status",
          "Report bridge health: service socket, Codex app, node_repl, policy mode.",
          read_only=True),
    _tool("browser_status",
          "Report the Chrome plugin runtime and the extension host the browser tools "
          "talk to (backend type/family/name, capabilities, held tabs), plus the browser "
          "policy: which sites may be read and which may be driven.",
          read_only=True),
    _tool("browser_tabs",
          "List the user's open top-level browser tabs (id, title, url, tab group) "
          "without claiming them. Only tabs on sites the browser policy lets you read "
          "are listed; the others are just counted in `hidden`.",
          read_only=True),
    _tool("browser_tab_context",
          "Read an open tab's title, url and visible page text (up to 40,000 "
          "characters). Needs read access to the tab's site; the tab is claimed only "
          "for the duration of the read.",
          {"tab_id": _prop("string", "Tab id from browser_tabs")},
          ["tab_id"], read_only=True),
    _tool("browser_claim_tab",
          "Claim an open tab and hold it for this server until browser_release runs, so "
          "later calls do not re-claim it. Needs write access to the tab's site. MCP "
          "only: a CLI call exits at once, so use browser_navigate / browser_click there.",
          {"tab_id": _prop("string", "Tab id from browser_tabs")},
          ["tab_id"]),
    _tool("browser_release",
          "Release every tab this server claimed, ending the browser session. Call it "
          "when finished with a tab claimed by browser_claim_tab. Never blocked by policy."),
    _tool("browser_navigate",
          "Load an http(s) URL in an open tab and wait for it to finish loading. Needs "
          "write access to both the tab's current site and the destination. Claims the "
          "tab for the duration of the call unless browser_claim_tab already holds it.",
          {"tab_id": _prop("string", "Tab id from browser_tabs"),
           "url": _prop("string", "Absolute http(s) URL to load")},
          ["tab_id", "url"]),
    _tool("browser_click",
          "Click the first element matching a CSS selector in an open tab, after "
          "scrolling it into view. Needs write access to the tab's site. Claims the tab "
          "for the duration of the call unless browser_claim_tab already holds it.",
          {"tab_id": _prop("string", "Tab id from browser_tabs"),
           "selector": _prop("string", "CSS selector, e.g. '#submit' or 'a.more'")},
          ["tab_id", "selector"]),
    _tool("frontmost_window",
          "Report which app and window is frontmost right now: bundle identifier, app "
          "name and window title. Shows what the user is looking at, and whether an "
          "app that has to be in front (see focus_app) already is.", read_only=True),
    _tool("focus_app",
          "Bring an app to the front (locally, via `open`, then verified against the "
          "service). Not needed before every action: native apps are driven in the "
          "background just as well. Use it for Electron and browser-based apps, whose "
          "tree and screenshot only catch up once they are in front, before a "
          "double-click or drag that is meant to select, and when an action fails with "
          "frontmostApplicationChanged.",
          {"app": _prop("string", "App name, full app path, or unambiguous bundle identifier")},
          ["app"]),
]


class ComputerUseServer(StdioServer):
    def __init__(self, screenshots=None, log=None, one_shot=False):
        super(ComputerUseServer, self).__init__(
            "codex-computer-use", VERSION, instructions=INSTRUCTIONS, log=log)
        self._log = log or (lambda *_: None)
        self.policy = config.load_policy()
        if screenshots:
            self.policy["screenshots"] = screenshots
        # One tool call per process (the CLI): nothing may be held across calls.
        self._one_shot = one_shot
        self.repl = None
        self._browser = None
        self._repl_lock = threading.Lock()
        self.handlers = {
            "tools/list": lambda params: {"tools": TOOLS},
            "tools/call": self.handle_tool_call,
        }

    def refresh_policy(self, screenshots=None):
        """Start over from the policy file, as every one-shot CLI call does.

        Approvals held in memory go with the old policy: what the next call may do is
        what a new process would be allowed (the file, and approvals.json). A broken
        file raises SystemExit, as at startup."""
        policy = config.load_policy()
        if screenshots:
            policy["screenshots"] = screenshots
        self.policy = policy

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

    def shutdown(self):
        """Leave nothing behind: release held browser tabs, stop the kernels."""
        if self._browser is not None:
            self._browser.close()
            self._browser = None
        self.reset_bridge()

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

    def _elicitation(self):
        """The approval prompt, or None when the client cannot show one."""
        return self.elicit if self.supports_elicitation() else None

    def authorised_app(self, app):
        if not isinstance(app, str) or not app.strip():
            raise ValueError("app is required")
        app = app.strip()
        target = policy_mod.resolve_target(self.bridge(), app)
        resolved = policy_mod.authorize(self.policy, target, app, elicitation=self._elicitation())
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
        return self._action(app, target, action, "click", args)

    def tool_type_text(self, args):
        app, target = self.authorised_app(args.get("app"))
        if "text" not in args:
            raise ValueError("text is required")
        text = str(args["text"])
        method = str(args.get("method") or "auto").lower()
        if method not in TYPE_METHODS:
            raise ValueError("method must be auto, keys, or paste")
        used = _typing_method(text) if method == "auto" else method
        outcome = {"method": used}
        if used == "keys":
            self._perform(app, target, {"type": {"_0": text}})
        else:
            left = self._type_by_paste(app, target, text, fall_back=method == "auto")
            if left:
                self._perform(app, target, {"type": {"_0": left}})
                outcome = {"method": "keys", "fallback_from": "paste"}
        # Return may have submitted the field and emptied it: nothing to look for then.
        return self._acted(app, target, "type_text", {"type": {"_0": text}}, args,
                           outcome, shows=None if "\n" in text else text)

    def _type_by_paste(self, app, target, text, fall_back):
        """Deliver `text` through the clipboard and return what is left for the keys.

        A newline stays a press of Return, as it is when typed, so each line is pasted
        on its own. When the app does not pick a paste up and `fall_back` is set, the
        rest is handed back if keys can produce it; otherwise the failure stands,
        because keys would silently drop every character the keyboard layout lacks.
        """
        lines = text.replace("\r\n", "\n").split("\n")
        for position, line in enumerate(lines):
            if position:
                self._perform(app, target, {"pressKey": {"_0": "Return"}})
            if not line:
                continue
            try:
                self._perform(app, target, {"paste": {"text": line, "format": "text"}})
            except RuntimeError as exc:
                left = "\n".join(lines[position:])
                if not (fall_back and _paste_unread(str(exc)) and left.isascii()):
                    raise
                self._log("paste was not picked up; typing the rest with keys")
                return left
        return ""

    def tool_paste(self, args):
        app, target = self.authorised_app(args.get("app"))
        if "text" not in args:
            raise ValueError("text is required")
        fmt = str(args.get("format") or "text").lower()
        if fmt not in PASTE_FORMATS:
            raise ValueError("format must be text, md, or html")
        action = {"paste": {"text": str(args["text"]), "format": fmt}}
        return self._action(app, target, action, "paste", args,
                            shows=str(args["text"]) if fmt == "text" else None)

    def tool_press_key(self, args):
        app, target = self.authorised_app(args.get("app"))
        key = str(args.get("key") or "")
        if not key.strip():
            raise ValueError("key is required")
        return self._action(app, target, {"pressKey": {"_0": key}}, "press_key", args)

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
        return self._action(app, target, action, "scroll", args)

    def tool_drag(self, args):
        app, target = self.authorised_app(args.get("app"))
        for key in ("from_x", "from_y", "to_x", "to_y"):
            if not _is_number(args.get(key)):
                raise ValueError("%s must be a finite number" % key)
        action = {"drag": {"from": [float(args["from_x"]), float(args["from_y"])],
                           "to": [float(args["to_x"]), float(args["to_y"])]}}
        return self._action(app, target, action, "drag", args)

    def tool_set_value(self, args):
        app, target = self.authorised_app(args.get("app"))
        element, value = self._element_id(args), str(args.get("value", ""))
        action = {"setValue": {"elementID": element, "value": value}}
        return self._action(app, target, action, "set_value", args, shows=value, element=element)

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
        return self._action(app, target, action, "select_text", args)

    def tool_perform_secondary_action(self, args):
        app, target = self.authorised_app(args.get("app"))
        action_name = str(args.get("action") or "")
        if not action_name.strip():
            raise ValueError("action is required")
        return self._action(app, target, {"performSecondaryAction": {
            "action": action_name,
            "elementID": self._element_id(args),
        }}, "perform_secondary_action", args)

    # -- browser -----------------------------------------------------------
    #
    # The service knows nothing about browsers, so only the policy's `browser`
    # section applies, judged per site from the tab's own url: "read" for page text,
    # "write" for claiming, clicking and navigating (see lib/policy.py).

    def browser_client(self):
        if self._browser is None:
            self._browser = HostClient(log=self._log)
        return self._browser

    def _browser_tab(self, tab_id):
        """The user's open tab with this id; its url is what the policy judges."""
        policy_mod.require_browser(self.policy)
        for tab in self.browser_client().tabs():
            if str(tab.get("id")) == str(tab_id).strip():
                return tab
        raise ValueError("no open browser tab has id %s; call browser_tabs for current ids"
                         % tab_id)

    def authorised_tab(self, args, level):
        """(tab, host) for args["tab_id"], once `level` access to its site is allowed."""
        tab = self._browser_tab(_required(args, "tab_id"))
        return tab, self._authorise_page(level, tab.get("url"))

    def _authorise_page(self, level, url):
        return policy_mod.authorize_browser(self.policy, level, url, self._elicitation())

    def tool_browser_status(self, args):
        plugin = browser_mod.plugin_paths()
        enabled = policy_mod.browser_enabled(self.policy)
        info = {
            "plugin": plugin["source"] if plugin else "(not installed)",
            "extensionHosts": [os.path.basename(p) for p in browser_mod.host_sockets()],
            "policy": dict(self.policy["browser"], mode=self.policy["mode"], enabled=enabled),
        }
        if not enabled:
            return self._json(info)
        try:
            info["backend"] = self.browser_client().info()
            info["heldTabs"] = self.browser_client().held_tabs()
        except BrowserError as exc:
            info["backend"] = None
            info["hint"] = str(exc)
        return self._json(info)

    def tool_browser_tabs(self, args):
        policy_mod.require_browser(self.policy)
        shown, hidden = policy_mod.readable_tabs(self.policy, self.browser_client().tabs())
        self._audit_browser("browser_tabs")
        listing = {"tabs": _render_tabs(shown), "hidden": hidden}
        if hidden:
            listing["hint"] = ("%d tab(s) are on sites the browser policy does not let you "
                               "read; the user can add those sites to \"browser\" -> \"read\" "
                               "in %s." % (hidden, config.policy_path()))
        return self._json(listing)

    def tool_browser_tab_context(self, args):
        tab, host = self.authorised_tab(args, "read")
        context = self.browser_client().tab_context(tab["id"], tab.get("url"))
        if policy_mod.url_host(context.get("url")) != host:
            # The page moved on since browser_tabs: its new site must be readable too.
            self._authorise_page("read", context.get("url"))
        self._audit_browser("browser_tab_context", tab, host)
        return self._json(context)

    def tool_browser_claim_tab(self, args):
        if self._one_shot:
            raise ValueError("browser_claim_tab needs a long-running MCP server: a CLI call "
                             "exits right away and has to release the tab again. Use "
                             "browser_navigate / browser_click, which claim and release "
                             "within one call.")
        tab, host = self.authorised_tab(args, "write")
        claimed = self.browser_client().claim_tab(tab["id"])
        claimed.update(url=tab.get("url"), title=tab.get("title"))
        self._audit_browser("browser_claim_tab", tab, host)
        return self._json(claimed)

    def tool_browser_release(self, args):
        """Never gated: a tightened policy must not be able to strand a claimed tab."""
        released = self._browser.release() if self._browser is not None else []
        self._audit_browser("browser_release")
        return self._json({"released": released})

    def tool_browser_navigate(self, args):
        url = str(_required(args, "url")).strip()
        if not policy_mod.url_host(url):
            raise ValueError("url must be an absolute http(s) URL")
        tab = self._browser_tab(_required(args, "tab_id"))
        if policy_mod.url_host(tab.get("url")):  # a blank page has nothing to lose
            self._authorise_page("write", tab.get("url"))
        host = self._authorise_page("write", url)
        landed = self.browser_client().navigate(tab["id"], url)
        if not policy_mod.browser_allowed(self.policy, "read",
                                          policy_mod.url_host(landed.get("url"))):
            landed.pop("title", None)  # redirected to a site we may not read
        self._audit_browser("browser_navigate", tab, host)
        return self._json(landed)

    def tool_browser_click(self, args):
        selector = _required(args, "selector")
        tab, host = self.authorised_tab(args, "write")
        outcome = self.browser_client().click(tab["id"], selector, host)
        self._audit_browser("browser_click", tab, host)
        return self._json(outcome)

    def _audit_browser(self, tool, tab=None, host=None):
        # Tab id and site only: full URLs can carry tokens and query secrets.
        config.audit(self.policy, {"event": "browser_action", "tool": tool,
                                   "tab": (tab or {}).get("id"), "host": host})

    # -- window focus ------------------------------------------------------

    def _frontmost(self, timeout=60.0):
        result = self.call(FRONTMOST_WINDOW, {}, timeout=timeout)
        return result if isinstance(result, dict) else {}

    def tool_frontmost_window(self, args):
        """Window-level API: which window the service would act on right now."""
        result = self._frontmost()
        config.audit(self.policy, {"event": "frontmost_window",
                                   "app": result.get("bundleIdentifier")})
        return self._json({key: result.get(key)
                           for key in ("bundleIdentifier", "name", "windowTitle")})

    def tool_focus_app(self, args):
        """Raise an app's window locally; no service request can do this."""
        _, target = self.authorised_app(args.get("app"))
        bundle, path = target.get("bundle_id") or "", target.get("app_path") or ""
        if not (bundle or path):
            raise RuntimeError("could not focus %s: no bundle identifier or app path"
                               % target["display_name"])
        _open_app(["-b", bundle] if bundle else ["-a", path], target["display_name"])
        frontmost = self._frontmost_bundle(bundle)
        config.audit(self.policy, {"event": "action", "tool": "focus_app", "app": bundle})
        return self._json({"ok": True, "tool": "focus_app", "app": bundle or path,
                           "frontmost": frontmost,
                           "focused": (frontmost == bundle) if bundle else None})

    def _frontmost_bundle(self, bundle, attempts=10):
        """Wait briefly for the app to actually reach the front, per the service."""
        current = None
        for _ in range(max(1, attempts)):
            time.sleep(0.2)
            try:
                current = self._frontmost(timeout=30.0).get("bundleIdentifier")
            except Exception as exc:
                self._log("could not verify focus: %s" % exc)
                return None
            if not bundle or current == bundle:
                break
        return current

    # -- helpers -----------------------------------------------------------

    def _action(self, app, target, action, tool_name, args, **shown):
        self._perform(app, target, action)
        return self._acted(app, target, tool_name, action, args, {}, **shown)

    def _perform(self, app, target, action):
        """Send one action, opening the app's session first if the service wants one."""
        payload = {"app": app, "action": action}
        try:
            self.call(PERFORM_ACTION, payload, timeout=180.0)
        except RuntimeError as exc:
            if not _needs_session(str(exc)):
                raise
            self._log("no active session; opening one for %s" % target["bundle_id"])
            self.call(GET_SKYSHOT, {"app": app}, timeout=180.0)
            self.call(PERFORM_ACTION, payload, timeout=180.0)

    def _acted(self, app, target, tool_name, action, args, outcome, shows=None, element=None):
        """Audit a finished action and answer it, with the new state under `observe`.

        `shows` is text the action should have left in the focused element (or in
        `element`). The state is only read when it is also returned: every read moves
        the baseline of the next diff, so a silent one would hide the action's effect
        from the caller's next get_app_state.
        """
        config.audit(self.policy, dict(outcome, event="action", tool=tool_name,
                                       app=target["bundle_id"],
                                       arguments=_redact(tool_name, action)))
        answer = dict({"ok": True, "tool": tool_name, "app": target["bundle_id"]}, **outcome)
        if not args.get("observe"):
            return self._text(json.dumps(answer))
        try:
            state = self._render_state(target, self.call(GET_SKYSHOT, {"app": app},
                                                         timeout=180.0))["content"]
        except (RuntimeError, ReplError) as exc:
            # The action went through; failing here would invite doing it twice.
            state = [{"type": "text", "text": "[state unavailable: %s]" % exc}]
        else:
            verified = _state_shows(state[0]["text"], shows, element)
            if verified is not None:
                answer["verified"] = verified
        return {"content": [{"type": "text", "text": json.dumps(answer)}] + state}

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
        text = _one_line_per_node(text)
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

    def _json(self, value):
        return self._text(json.dumps(value, indent=2, ensure_ascii=False))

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
        "cliDaemon": _daemon_report(),
    }
    info.update(_policy_report(policy))
    plugin = browser_mod.plugin_paths()
    info["browserPlugin"] = plugin["source"] if plugin else "(not installed)"
    if not vendor:
        info["vendorHint"] = guard.fetch_vendor_hint()
    return info


def _daemon_report():
    """off | not running | running (pid N): the process that serves `--call`."""
    if not daemon.idle_seconds():
        return "off (CUA_DAEMON_IDLE=0)"
    resident = daemon.ping()
    return "running (pid %s)" % resident["pid"] if resident else "not running"


def _policy_report(policy):
    return {
        "policyMode": policy["mode"],
        "policyPath": config.policy_path(),
        "screenshots": policy["screenshots"],
        "approvalPrompt": policy["approvals"]["prompt"],
        "temporaryApprovalMinutes": policy["approvals"]["temporary_minutes"],
        "approvalPending": dialog.pending(),
    }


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


def _typing_method(text):
    """`keys` or `paste`: what type_text's `auto` uses for this text.

    Key presses only produce what the current keyboard layout has, so the service
    drops CJK, emoji and accented letters under every input source. With an input
    method active (Pinyin, Kana, ...) ASCII punctuation is at risk too, because the
    method gets the keys first. Letters, digits and spaces arrive either way.
    """
    if not text.isascii():
        return "paste"
    plain = all(char.isalnum() or char in " \t\r\n" for char in text)
    return "keys" if plain or _ascii_keyboard() else "paste"


# The last answer of _ascii_keyboard() and when it expires (time.monotonic()).
_KEYBOARD = {"ascii": False, "until": 0.0}


def _ascii_keyboard():
    """True when a plain keyboard layout is selected, not an input method.

    Asked of the system at most every three seconds: the selection changes when the
    user switches it, not between two calls of a tool.
    """
    now = time.monotonic()
    if now >= _KEYBOARD["until"]:
        _KEYBOARD.update(ascii=_read_ascii_keyboard(), until=now + 3.0)
    return _KEYBOARD["ascii"]


def _read_ascii_keyboard():
    """Read the selected input sources from the HIToolbox preferences, which follow
    the input menu at once. Unreadable counts as an input method: that costs a paste,
    the other mistake costs characters."""
    try:
        exported = subprocess.run(["defaults", "export", "com.apple.HIToolbox", "-"],
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  timeout=5).stdout
        sources = plistlib.loads(exported).get("AppleSelectedInputSources") or []
        kinds = [source.get("InputSourceKind") for source in sources
                 if isinstance(source, dict)]
    except Exception:
        return False
    return ("Keyboard Layout" in kinds
            and not any(kind in ("Input Mode", "Keyboard Input Method") for kind in kinds))


def _paste_unread(message):
    """The service's complaint when the target app never took the clipboard."""
    return "read the clipboard" in (message or "").lower()


_FOCUSED = "The focused UI element is "
# What can follow the nodes instead of, or after, the focused element: the selected
# text in a fence, the selected elements, and a note about either.
_SELECTED_TEXT = "Selected text: ```"
_SELECTED_NODES = "Selected:"
_NOTE = "Note: Pay special attention"
# How a node's line starts, in a tree and (after ~ or +) in a diff. A line of a value
# can start the same way: "3 apples".
_NODE_START = re.compile(r"[~+]?\t*\d+ ")


def _ends_nodes(line):
    return line == _SELECTED_NODES or line.startswith((_SELECTED_TEXT, _NOTE))


def _one_line_per_node(text):
    """Show the line breaks inside element values as `\\n`, so every node is one line.

    The service prints a value as it is: the second line of a text area starts at
    column 0 and reads like another node. A line that does not start like a node is
    therefore joined to the node above it. One that does (a value's own "3 apples")
    cannot be told from a node in general and stays where it is, except in the focused
    element: the text repeats that element in full after the nodes, which gives its
    exact extent. Indices are never touched, and what follows the nodes (the selection
    and the note about it) is passed through.
    """
    tree, focused, rest = text, None, ""
    cut = text.rfind("\n" + _FOCUSED)
    if cut >= 0 and _NODE_START.match(text, cut + 1 + len(_FOCUSED)):
        focused = text[cut + 1 + len(_FOCUSED):]
        stops = [at for at in (focused.find("\n" + _SELECTED_TEXT),
                               focused.find("\n" + _SELECTED_NODES + "\n"),
                               focused.find("\n" + _NOTE)) if at >= 0]
        if stops:
            focused, rest = focused[:min(stops)], focused[min(stops):]
        tree = _join_focused(text[:cut], focused)
    lines = tree.split("\n")
    shown, in_node = [], False
    for position, line in enumerate(lines):
        if _ends_nodes(line):
            shown.extend(lines[position:])
            break
        # A blank line right before what follows the nodes separates the two;
        # anywhere else in a node it is the value's own trailing line break.
        separator = line == "" and (position + 1 == len(lines)
                                    or _ends_nodes(lines[position + 1]))
        if _NODE_START.match(line):
            shown.append(line)
            in_node = True
        elif in_node and not separator:
            shown[-1] += "\\n" + line
        else:
            shown.append(line)
            in_node = False
    if focused is not None:
        shown.append(_FOCUSED + focused.replace("\n", "\\n") + rest)
    return "\n".join(shown)


def _join_focused(tree, focused):
    """`tree` with the focused element's lines joined, wherever it stands as a node."""
    if "\n" not in focused:
        return tree
    start = tree.find(focused)
    while start >= 0:
        line_start = tree.rfind("\n", 0, start) + 1
        end = start + len(focused)
        if (re.fullmatch(r"[~+]?\t*", tree[line_start:start])
                and (end == len(tree) or tree[end] == "\n")):
            return tree[:start] + focused.replace("\n", "\\n") + tree[end:]
        start = tree.find(focused, start + 1)
    return tree


def _state_shows(state, shows, element=None):
    """Whether a rendered state has `shows` in the focused element, or in `element`.

    None when there is nothing to look for or the state does not list that element
    (a diff leaves unchanged ones out), so False always means it was looked at.
    """
    if not shows:
        return None
    if element is None:
        own = re.compile(re.escape(_FOCUSED))
    else:  # its line in the tree or diff, or its repeat as the focused element
        own = re.compile(r"(?:%s|[~+]?\t*)%s " % (re.escape(_FOCUSED), re.escape(str(element))))
    lines = [line for line in state.split("\n") if own.match(line)]
    if not lines:
        return None
    needle = shows.replace("\n", "\\n")
    return any(needle in line for line in lines)


def _read_image(url):
    """Fetch a skyshot and return (base64, mimeType).

    The service currently hands back JFIF/JPEG despite the `.png` naming, so the
    media type is sniffed from the payload rather than assumed.
    """
    if url.startswith("file://"):
        with open(_file_path(url), "rb") as fh:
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


def _required(args, key):
    value = args.get(key)
    if value is None or not str(value).strip():
        raise ValueError("%s is required" % key)
    return value


def _open_app(argv, name):
    """`open <argv>`: bring an app to the front, or explain why it did not come."""
    try:
        subprocess.run(["open"] + argv, check=True, capture_output=True, timeout=30)
    except subprocess.TimeoutExpired:
        raise RuntimeError("focusing %s timed out" % name)
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or b"").decode("utf-8", "replace").strip()
        raise RuntimeError("could not focus %s (%s): %s" % (name, argv[-1], detail or exc))


def _render_tabs(tabs):
    """The user's tabs, trimmed to what a caller needs to pick one."""
    rendered = []
    for tab in tabs or []:
        entry = {key: tab[key] for key in ("id", "title", "url", "tabGroup", "lastOpened")
                 if tab.get(key) is not None}
        if entry:
            rendered.append(entry)
    return rendered


def _file_path(url):
    """Local path of a `file://` URL; anything else is returned unchanged."""
    if url.startswith("file://"):
        return urllib.request.url2pathname(urllib.parse.urlparse(url).path)
    return url


def _state_file(kind, name):
    """A fresh, timestamped path under <state>/<kind>/.

    The stamp goes down to the millisecond: calls through the CLI daemon come several
    a second, and a name that only carried the second let one screenshot replace another.
    """
    directory = os.path.join(config.state_dir(), kind)
    os.makedirs(directory, exist_ok=True)
    now = time.time()
    while True:
        stamp = "%s-%03d" % (time.strftime("%Y%m%d-%H%M%S", time.localtime(now)),
                             int(now * 1000) % 1000)
        path = os.path.join(directory, "%s-%s" % (stamp, name))
        if not os.path.exists(path):
            return path
        now += 0.001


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
    try:
        reply = daemon.call({"tool": args.call, "arguments": tool_args,
                             "screenshots": args.screenshots})
    except daemon.Lost as exc:
        reply = {"failed": str(exc)}
    if reply is None:  # no daemon for this call: bring up a bridge of our own
        server = ComputerUseServer(screenshots=args.screenshots, log=_log, one_shot=True)
        try:
            payload = _tool_payload(server, args.call, tool_args)
        finally:
            server.shutdown()
    elif "exit" in reply:
        raise SystemExit(reply["exit"])
    else:
        payload = reply.get("payload") or {
            "tool": args.call, "isError": True,
            "content": [{"type": "text", "text": str(reply.get("failed") or "no answer")}]}
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 1 if payload["isError"] else 0


def _tool_payload(server, tool, tool_args):
    """Run one tool and shape its MCP result for the CLI: images become file paths."""
    result = server.handle_tool_call({"name": tool, "arguments": tool_args})
    keep = server.policy["screenshots_keep"]
    content = [_spill_image(block, tool, keep) if block.get("type") == "image" else block
               for block in result.get("content") or []]
    return {"tool": tool, "isError": bool(result.get("isError")), "content": content}


def _cmd_daemon(args):
    """Serve `--call` requests over the state directory's socket until idle.

    Each request is a one-shot CLI call that happens to find the bridge open: the
    policy is read again, nothing approved in memory carries over, and a tab cannot
    be held from one request to the next.
    """
    server = ComputerUseServer(log=_log, one_shot=True)

    def handle(request):
        try:
            server.refresh_policy(request.get("screenshots"))
        except SystemExit as exc:  # a broken policy file ends the call, not the daemon
            return {"exit": str(exc)}
        return {"payload": _tool_payload(server, str(request.get("tool")),
                                         request.get("arguments") or {})}

    resident = daemon.Daemon(handle, _log)
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda _number, _frame: resident.leaving.set())
    try:
        code = resident.run()
    finally:
        server.shutdown()
    # Connection threads may still sit in a read; leave as _terminate() does.
    os._exit(code)


def _cmd_remove_agent(args):
    daemon.stop()  # or it lingers, holding a bridge to a service that is gone
    return _report(guard.uninstall_agent(log=_log))


def _cmd_stop_daemon(args):
    print("daemon stopped" if daemon.stop() else "no daemon is running")
    return 0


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


def _spill_image(block, tool, keep=0):
    """Write an image block under the state dir; return a block that points at it.

    `keep` is the policy's `screenshots_keep`. Every call adds a file of 100-900 KB,
    so without a cap the directory grows by hundreds of megabytes.
    """
    try:
        path = _state_file("screenshots", tool + _IMAGE_EXTENSIONS.get(block.get("mimeType"),
                                                                       ".img"))
        with open(path, "wb") as fh:
            fh.write(base64.b64decode(block["data"]))
    except Exception as exc:
        return {"type": "text", "text": "[screenshot could not be saved: %s]" % exc}
    if keep:
        _prune_screenshots(os.path.dirname(path), keep)
    return {"type": "image", "path": path, "mimeType": block.get("mimeType")}


# What _state_file() names a spilled screenshot: YYYYMMDD-HHMMSS-mmm-<tool>.<extension>
# (releases before the CLI daemon left the milliseconds out).
_SPILLED_NAME = re.compile(r"\d{8}-\d{6}-.+\.(?:jpg|png|webp|gif|img)$")


def _prune_screenshots(directory, keep):
    """Delete all but the `keep` newest spilled screenshots in `directory`.

    The timestamp leads the name, so name order is age order. Files this module did
    not name are left alone, and one that cannot be removed is skipped.
    """
    try:
        names = sorted(name for name in os.listdir(directory) if _SPILLED_NAME.match(name))
    except OSError:
        return
    for name in names[:max(len(names) - keep, 0)]:
        try:
            os.remove(os.path.join(directory, name))
        except OSError:
            pass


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
    server = ComputerUseServer(screenshots=args.screenshots, log=_log, one_shot=True)
    try:
        print(json.dumps(server.status(), indent=2))
    finally:
        server.shutdown()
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
    ("--daemon", {"action": "store_true",
                  "help": "serve --call requests from one resident process until idle; "
                          "--call starts it by itself (CUA_DAEMON_IDLE=0 turns it off)"}),
    ("--stop-daemon", {"action": "store_true", "help": "stop that resident process and exit"}),
]

# One-shot commands, checked in this order; the first flag that is set wins.
_COMMANDS = [
    ("remove_agent", _cmd_remove_agent),
    ("vendor", _cmd_vendor),
    ("vendor_list", lambda args: vendor_fetch.main(["--list"],
                                                    default_dest=config.VENDOR_HOME_TREE)),
    ("fetch_vendor", _cmd_fetch_vendor),
    ("install_vendor", lambda args: _report(
        guard.install_vendor(args.install_vendor, log=_log, force=args.force))),
    ("install_agent", lambda args: _report(guard.install_agent(log=_log))),
    ("list_tools", _cmd_list_tools),
    ("stop_daemon", _cmd_stop_daemon),
    ("daemon", _cmd_daemon),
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
    # Hosts stop a server with SIGTERM (Ctrl-C sends SIGINT): clean up, then leave.
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda number, _frame: _terminate(server, number))
    try:
        return server.run()
    finally:
        server.shutdown()


def _terminate(server, signum):
    """Release held tabs and the kernels, then exit without interpreter finalization.

    The stdin reader thread is still blocked in read() holding the buffer's lock, and
    finalizing sys.stdin under it aborts the interpreter ("Fatal Python error:
    _enter_buffered_busy"), which macOS then reports as a crash. A second signal
    during the cleanup kills the process outright.
    """
    signal.signal(signum, signal.SIG_DFL)
    try:
        server.shutdown()
    finally:
        os._exit(128 + signum)


if __name__ == "__main__":
    sys.exit(main())
