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
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from lib import browser as browser_mod
from lib import config, dialog, guard, policy as policy_mod, vendor_fetch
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
          "name and window title. Actions need the target app in front, so this is how "
          "to check before acting.", read_only=True),
    _tool("focus_app",
          "Bring an app to the front (locally, via `open`, then verified against the "
          "service). Actions require the target app to be frontmost and no service request "
          "raises a window, so use this before acting when the app may be behind others.",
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
    }
    info.update(_policy_report(policy))
    plugin = browser_mod.plugin_paths()
    info["browserPlugin"] = plugin["source"] if plugin else "(not installed)"
    if not vendor:
        info["vendorHint"] = guard.fetch_vendor_hint()
    return info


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
    """A fresh, timestamped path under <state>/<kind>/."""
    directory = os.path.join(config.state_dir(), kind)
    os.makedirs(directory, exist_ok=True)
    return os.path.join(directory, "%s-%s" % (time.strftime("%Y%m%d-%H%M%S"), name))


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
    server = ComputerUseServer(screenshots=args.screenshots, log=_log, one_shot=True)
    try:
        result = server.handle_tool_call({"name": args.call, "arguments": tool_args})
    finally:
        server.shutdown()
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
        path = _state_file("screenshots", tool + _IMAGE_EXTENSIONS.get(block.get("mimeType"),
                                                                       ".img"))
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
