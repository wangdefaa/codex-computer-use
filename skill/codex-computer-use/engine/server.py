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
import email.utils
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

# The engine may sit inside a signed app bundle: leave no bytecode beside it.
sys.dont_write_bytecode = True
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
  - A browser showing a site the user has put on the deny list is not read, and
    nothing is done in it until it shows another page.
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
          "tab for the duration of the call unless browser_claim_tab already holds it. "
          "If it ends on a site you may not read, only that site is returned.",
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
        self._screenshots = screenshots
        # One tool call per process (the CLI): nothing may be held across calls.
        self._one_shot = one_shot
        # A server that lasts as long as an MCP session follows edits to the policy
        # and approvals files; this is what they looked like when last read.
        self._policy_stamp = _file_stamp(config.policy_path())
        self._approvals_stamp = _file_stamp(config.approvals_path())
        self._policy_error = None
        # Apps whose window last showed a site on the browser deny list: {bundle: hosts}.
        self._shown_denied = {}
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
        self._shown_denied = {}

    def follow_policy_files(self):
        """Take over what was edited since the last call.

        A changed policy file replaces the policy; one that cannot be used stops every
        tool until it is fixed, as it would stop a start. Approvals withdrawn from
        approvals.json are withdrawn here too, so revoking one reaches a running session.
        """
        stamp = _file_stamp(config.policy_path())
        if stamp != self._policy_stamp:
            self._policy_stamp = stamp
            try:
                policy = config.load_policy()
            except SystemExit as exc:
                self._policy_error = str(exc)
                self._log("the policy file changed and cannot be used: %s" % exc)
            else:
                policy["_session_approvals"] = self.policy.get("_session_approvals", {})
                if self._screenshots:
                    policy["screenshots"] = self._screenshots
                self.policy, self._policy_error = policy, None
                self._log("the policy file changed: read again (mode: %s)" % policy["mode"])
                config.audit(policy, {"event": "policy_reloaded", "mode": policy["mode"]})
        stamp = _file_stamp(config.approvals_path())
        if stamp != self._approvals_stamp:
            self._approvals_stamp = stamp
            held = self.policy.get("_session_approvals") or {}
            if held and self.policy["approvals"]["persist"]:
                stored = config.load_approvals()
                self.policy["_session_approvals"] = {
                    key: grant for key, grant in held.items()
                    if config.approval_active(stored.get(key))}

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
        self._log("restarting Computer Use service")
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

    def request(self, request_type, payload, timeout=120.0):
        """One service request and its reply, restarting the bridge once on transport loss.

        A session can outlive the service (its LaunchAgent removed, a crash): the
        kernel is still up, the socket is not. Every request comes through here,
        the one that asks about the app included, since that is the first one of
        any app tool and so the one that finds out.
        """
        reply = self.bridge().request(request_type, payload, timeout=timeout)
        if not reply.get("ok") and reply.get("kind") == "transport":
            self._log("transport failure, restarting bridge: %s" % reply.get("error"))
            self.reset_bridge()
            reply = self.bridge().request(request_type, payload, timeout=timeout)
        return reply

    def call(self, request_type, payload, timeout=120.0):
        """The result of a service request, or RuntimeError with what went wrong."""
        reply = self.request(request_type, payload, timeout=timeout)
        if reply.get("ok"):
            return reply.get("result")
        raise RuntimeError(reply.get("error") or json.dumps(reply))

    # -- policy ------------------------------------------------------------

    def authorised_app(self, app):
        if not isinstance(app, str) or not app.strip():
            raise ValueError("app is required")
        app = app.strip()
        target = policy_mod.resolve_target(self.request, app)
        resolved = policy_mod.authorize(self.policy, target, app)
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
        if not self._one_shot:
            self.follow_policy_files()
        if self._policy_error and name not in ("computer_use_status", "browser_release"):
            return self._error("%s\nNothing runs until the policy file is fixed."
                               % self._policy_error)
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
        raise ValueError("no open browser tab has that id; call browser_tabs for current ids")

    def authorised_tab(self, args, level):
        """(tab, host) for args["tab_id"], once `level` access to its site is allowed."""
        tab = self._browser_tab(_required(args, "tab_id"))
        return tab, self._authorise_page(level, tab.get("url"))

    def _authorise_page(self, level, url):
        return policy_mod.authorize_browser(self.policy, level, url)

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
        dest = policy_mod.url_host(url)
        if not dest:
            raise ValueError("url must be an absolute http(s) URL")
        tab = self._browser_tab(_required(args, "tab_id"))
        if "*" in dest:
            self._authorise_page("write", url)
        if policy_mod.url_host(tab.get("url")):  # a blank page has nothing to lose
            self._authorise_page("write", tab.get("url"))
        host = self._authorise_page("write", url)
        landed = self.browser_client().navigate(tab["id"], url)
        reached = policy_mod.url_host(landed.get("url"))
        if not policy_mod.browser_allowed(self.policy, "read", reached):
            # Redirected to a site we may not read: name the site only. A full address can
            # carry a token (a sign-in callback's code), which browser_tabs and the audit
            # keep back as well.
            landed.pop("title", None)
            landed.pop("url", None)
            landed["host"] = reached
            landed["hint"] = ("It landed on a page the browser policy does not let you read, so "
                              "only its site is shown; the user can allow that site under "
                              "\"browser\" -> \"read\" in %s." % config.policy_path())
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
        shown = policy_mod.denied_hosts(self.policy, self._shown_denied.get(target["bundle_id"]))
        if shown:
            raise policy_mod.Denied(
                "%s was last seen showing %s, which is on the browser deny list (%s). "
                "Nothing is done in it until get_app_state finds another page in front."
                % (target["display_name"], ", ".join(shown), config.policy_path()))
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
        except (RuntimeError, ReplError, policy_mod.Denied) as exc:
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
        self._refuse_denied_sites(target, skyshot)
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

    def _refuse_denied_sites(self, target, skyshot):
        """A browser driven as an app is still bound by the browser deny list.

        With every state of a browser the service names the hosts of the page in the
        front tab, frames included. If one is on the deny list the state is withheld,
        tree and screenshot alike, and the app is not acted on again until a later
        look finds another page there. A one-shot call cannot remember that, so from
        the command line only the reading is refused.
        """
        hosts = policy_mod.denied_hosts(self.policy, skyshot.get("observedHostnames"))
        if not hosts:
            self._shown_denied.pop(target["bundle_id"], None)
            return
        self._shown_denied[target["bundle_id"]] = hosts
        raise policy_mod.Denied(
            "%s is showing %s, which is on the browser deny list (%s), so its window is "
            "not read. Ask the user to move to another page, then call get_app_state again."
            % (target["display_name"], ", ".join(hosts), config.policy_path()))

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
        probe = self.probe()
        info = _environment_report(self.policy)
        info.update(probe)
        if self._policy_error:
            info["policyError"] = self._policy_error
        return info

    def probe(self):
        """Connect through the bridge and say whether the service answers."""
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
        "codexApp": config.codex_app() or "(not found)",
        "codexAppRunning": guard.codex_app_running(),
        "cuaServiceApp": config.cua_service_app(),
        "vendorDir": vendor or "(none)",
        "vendorCandidates": [e["path"] for e in config.vendor_report() if e["usable"]],
        "vendorHome": config.VENDOR_HOME_TREE,
        "launchAgent": guard.agent_plist_path() if guard.agent_installed() else "(not installed)",
        "launchAgentLoaded": guard.agent_loaded(),
        "nodeRepl": config.node_repl_command()[0],
        "cliDaemon": _daemon_report(),
        "approvalDialog": dialog.console_helper() or "osascript",
    }
    info.update(_policy_report(policy))
    plugin = browser_mod.plugin_paths()
    info["browserPlugin"] = plugin["source"] if plugin else "(not installed)"
    info["browserPluginVersion"] = plugin["version"] if plugin else None
    # Extension hosts a browser is running right now, and which browsers those are;
    # read from the process table, never connected to.
    hosts = browser_mod.connected_browsers() if plugin else []
    info["browserHosts"] = len(hosts)
    info["browserApps"] = sorted(set(name for name in hosts if name))
    if not vendor:
        info["vendorHint"] = guard.fetch_vendor_hint()
    return info


def _daemon_report():
    """off | not running | running (pid N): the process that serves `--call`."""
    if not daemon.idle_seconds():
        return "off (CUA_DAEMON_IDLE=0)"
    resident = daemon.ping()
    return "running (pid %s)" % resident["pid"] if resident else "not running"


def _file_stamp(path):
    """Changes whenever the file does: (mtime, size), or None while there is none."""
    try:
        info = os.stat(path)
    except OSError:
        return None
    return info.st_mtime_ns, info.st_size


def _policy_report(policy):
    return {
        "policyMode": policy["mode"],
        "policyPath": config.policy_path(),
        "screenshots": policy["screenshots"],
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


# --------------------------------------------------------------------------
# --manage: what the console app (app/) asks for. It shows and edits the state
# files but never writes one itself: every change comes through here, so it is
# checked by the code that will later read it. JSON out; exit 1 with {"ok": false}.
# --------------------------------------------------------------------------

MANAGE_OPS = ("paths", "status", "policy-get", "policy-set", "approvals", "approval-revoke",
              "vendor", "vendor-feed")


def _cmd_manage(args):
    try:
        answer = _MANAGE[args.manage]()
    except SystemExit as exc:  # a policy the server would refuse to start on
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1
    except (OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": "%s" % exc}, ensure_ascii=False))
        return 1
    print(json.dumps(answer, ensure_ascii=False, indent=2))
    return 0


def _manage_input():
    """The JSON object on stdin."""
    raw = "" if sys.stdin.isatty() else sys.stdin.read()
    value = json.loads(raw) if raw.strip() else None
    if not isinstance(value, dict):
        raise ValueError("this operation reads a JSON object from stdin")
    return value


def _usable_policy():
    """(the policy in force, None), or (the defaults, why the file cannot be used)."""
    try:
        return config.load_policy(), None
    except SystemExit as exc:
        return config.policy_from(None), str(exc)


def _manage_paths():
    policy, _ = _usable_policy()
    state = config.state_dir()
    return {"version": VERSION, "consoleBundleId": config.CONSOLE_BUNDLE_ID, "state": state,
            "policy": config.policy_path(), "approvals": config.approvals_path(),
            "audit": config.audit_path(policy),
            "screenshots": os.path.join(state, "screenshots"),
            "logs": {"daemon": os.path.join(state, daemon.LOG_NAME),
                     "service": os.path.join(state, "service.log"),
                     "shim": os.path.join(state, "appserver-shim.log")}}


def _manage_status():
    """computer_use_status without the probe: it reports, and starts nothing."""
    policy, error = _usable_policy()
    info = _environment_report(policy)
    info["policyError"] = error
    return info


def _manage_policy_get():
    stored, error = config.stored_policy()
    policy = None
    if error is None:
        try:
            policy = config.policy_from(stored)
        except SystemExit as exc:
            error = str(exc)
    return {"path": config.policy_path(), "exists": os.path.isfile(config.policy_path()),
            "stored": stored, "policy": policy, "error": error,
            "defaults": config.policy_from(None)}


def _manage_policy_set():
    policy = config.write_policy(_manage_input())
    config.audit(policy, {"event": "policy_written", "mode": policy["mode"],
                          "allow": len(policy["allow"]), "deny": len(policy["deny"]),
                          "browser": {name: len(policy["browser"][name])
                                      for name in config.BROWSER_LISTS}})
    return {"ok": True, "policy": policy}


def _manage_approvals():
    listed = []
    for key, grant in sorted(config.load_approvals().items()):
        level, host = "", ""
        if key.startswith("browser:"):
            level, _, host = key[len("browser:"):].partition(":")
        listed.append({"key": key, "kind": "browser" if host else "app",
                       "target": host or key, "level": level or None,
                       "always": grant == "accepted",
                       "until": grant.get("until") if isinstance(grant, dict) else None,
                       "active": config.approval_active(grant)})
    return {"path": config.approvals_path(), "approvals": listed}


def _manage_approval_revoke():
    asked = _manage_input()
    if asked.get("all") is True:
        keys = None
    else:
        keys = asked.get("keys")
        if not (isinstance(keys, list) and all(isinstance(k, str) for k in keys)):
            raise ValueError('pass {"keys": [...]} or {"all": true}')
    gone = config.remove_approvals(keys)
    policy, _ = _usable_policy()
    for key in gone:
        config.audit(policy, {"event": "approval_revoked", "target": key})
    return {"ok": True, "removed": gone}


def _manage_vendor():
    """The runtime in use, where it came from, and what it could be replaced from."""
    tree = config.vendor_dir()
    service = config.cua_service_app()
    info = config.bundle_info(service)
    return {"inUse": tree, "home": config.VENDOR_HOME_TREE,
            "service": {"path": service if os.path.isdir(service) else None,
                        # What System Settings lists it as, for the two permissions.
                        "name": info.get("CFBundleDisplayName") or info.get("CFBundleName"),
                        "version": info.get("CFBundleShortVersionString"),
                        "build": info.get("CFBundleVersion")},
            "provenance": _vendor_provenance(tree),
            "previous": _previous_runtime(),
            "verified": [entry["version"] for entry in vendor_fetch.VERIFIED_VERSIONS],
            "candidates": config.vendor_report(),
            "copySource": guard.install_origin(config.VENDOR_HOME_TREE),
            "arch": vendor_fetch.feed_arch(), "feed": vendor_fetch.FEED_URL}


def _previous_runtime():
    """The runtime `--restore-vendor` would bring back, or None."""
    kept = vendor_fetch.previous_tree(config.VENDOR_HOME_TREE)
    if not vendor_fetch.tree_complete(kept):
        return None
    info = config.bundle_info(os.path.join(kept, config.VENDOR_SERVICE_SUBPATH))
    return {"path": kept, "version": info.get("CFBundleShortVersionString"),
            "build": info.get("CFBundleVersion"), "provenance": _vendor_provenance(kept)}


def _vendor_provenance(tree):
    """What `--fetch-vendor` wrote next to a runtime it installed; None for any other.

    `verified` is judged against today's list, not the mark written at download
    time: a build is downloaded and exercised first and joins the list afterwards.
    """
    try:
        with open(os.path.join(tree or "", "provenance.json"), "r", encoding="utf-8") as fh:
            record = json.load(fh)
        feed, origin = record.get("feed") or {}, record.get("origin") or {}
        tested = {entry["version"] for entry in vendor_fetch.VERIFIED_VERSIONS}
        return {"version": feed.get("version"), "released": feed.get("release_date"),
                "verified": feed.get("version") in tested,
                "fetchedAt": record.get("fetched_at"), "origin": origin.get("kind"),
                "signatureChecked": bool((record.get("signature") or {}).get("checked"))}
    except (OSError, ValueError, AttributeError):
        return None


def _manage_vendor_feed():
    """The builds OpenAI's feed offers this Mac. Reads the feed; downloads nothing."""
    try:
        releases = vendor_fetch.parse_appcast(vendor_fetch.fetch_bytes(vendor_fetch.FEED_URL,
                                                                       timeout=30))
    except Exception as exc:
        raise ValueError("could not read %s: %s" % (vendor_fetch.FEED_URL, exc))
    arch = vendor_fetch.feed_arch()
    verified = {entry["version"] for entry in vendor_fetch.VERIFIED_VERSIONS}
    listed = [{"version": release["version"], "build": release["build"],
               "published": _epoch(release["date"]), "bytes": release["length"],
               "minimumSystem": release["min_os"], "verified": release["version"] in verified,
               "signed": bool(release["ed_signature"])}
              for release in releases if vendor_fetch.arch_matches(release, arch)]
    return {"feed": vendor_fetch.FEED_URL, "arch": arch, "releases": listed}


def _epoch(date):
    """Seconds since 1970 for an RFC 2822 date, or None."""
    try:
        return int(email.utils.parsedate_to_datetime(date).timestamp())
    except (TypeError, ValueError):
        return None


_MANAGE = {"paths": _manage_paths, "status": _manage_status,
           "policy-get": _manage_policy_get, "policy-set": _manage_policy_set,
           "approvals": _manage_approvals, "approval-revoke": _manage_approval_revoke,
           "vendor": _manage_vendor, "vendor-feed": _manage_vendor_feed}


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
    print("resolved: %s" % (resolved or "(none)"))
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
    code = vendor_fetch.main(argv, default_dest=config.VENDOR_HOME_TREE)
    if code == 0 and not args.dry_run:
        _runtime_replaced(config.VENDOR_HOME_TREE)
    return code


def _runtime_replaced(tree):
    """When `tree` is the runtime in use, nothing may keep running what it replaced."""
    in_use = config.vendor_dir()
    if in_use and os.path.realpath(in_use) == os.path.realpath(os.path.expanduser(tree)):
        daemon.stop()
        guard.retire_running(log=_log)


def _cmd_install_vendor(args):
    ok, detail = guard.install_vendor(args.install_vendor, log=_log, force=args.force)
    if ok:
        _runtime_replaced(args.install_vendor)
    return _report((ok, detail))


def _cmd_restore_vendor(args):
    ok, detail = guard.restore_vendor(args.restore_vendor, log=_log)
    if ok:
        _runtime_replaced(args.restore_vendor)
    return _report((ok, detail))


def _cmd_list_tools(args):
    print(json.dumps({
        "server": {"name": "codex-computer-use", "version": VERSION},
        "tools": [{"name": t["name"], "description": t["description"],
                   "inputSchema": t["inputSchema"]} for t in TOOLS],
    }, indent=2, ensure_ascii=False))
    return 0


def _cmd_preflight(args):
    """Check every prerequisite, the signed connection included, and leave nothing running.

    The service exits when its last client leaves. One that was started only to see
    whether its socket answers has never had a client, so it would stay up for good;
    going through the bridge is both the real test and what lets it go.
    """
    info = guard.preflight(log=_log)
    server = ComputerUseServer(screenshots=args.screenshots, log=_log, one_shot=True)
    try:
        probe = server.probe()
    finally:
        server.shutdown()
    info["bridge"] = probe["bridge"]
    info["app_server"] = "reachable" if probe.get("appServerReachable") else "not reachable"
    for key, value in sorted(info.items()):
        if key != "node_repl_env":
            print("%-14s %s" % (key, value))
    return 0 if probe["bridge"] == "running" and probe.get("appServerReachable") else 1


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
    ("--restore-vendor", {"nargs": "?", "const": config.VENDOR_HOME_TREE, "metavar": "DIR",
                          "help": "swap the runtime in DIR with the one the last "
                                  "--fetch-vendor / --install-vendor replaced "
                                  "(kept as DIR.previous) and exit"}),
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
    ("--manage", {"metavar": "OP", "choices": MANAGE_OPS,
                  "help": "the console app's interface to the policy, approvals and state "
                          "files, as JSON: %s. policy-set and approval-revoke read a JSON "
                          "object from stdin and check it before anything is written"
                          % " | ".join(MANAGE_OPS)}),
]

# One-shot commands, checked in this order; the first flag that is set wins.
_COMMANDS = [
    ("manage", _cmd_manage),
    ("remove_agent", _cmd_remove_agent),
    ("vendor", _cmd_vendor),
    ("vendor_list", lambda args: vendor_fetch.main(["--list"],
                                                    default_dest=config.VENDOR_HOME_TREE)),
    ("fetch_vendor", _cmd_fetch_vendor),
    ("install_vendor", _cmd_install_vendor),
    ("restore_vendor", _cmd_restore_vendor),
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
