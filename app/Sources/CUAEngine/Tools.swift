import Foundation

/// What a host is told about the tools: names, descriptions and argument schemas.
/// The texts are the Python engine's, word for word; a test holds the two together.
public enum Catalogue {
    public static let instructions = """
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
          - get_app_state takes query="text" to return only the matching elements and
            the ones they are inside, and max_elements=N to cap the count. Both read the
            full tree, and the indices are that tree's.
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
          - A failure with a known way out ends with a "Hint:" line, and with a "Next:"
            line naming a read-only call when there is one.

        """

    typealias Properties = [String: [String: Any]]

    /// One JSON-schema property.
    static func prop(_ kind: String, _ description: String? = nil, values: [String]? = nil,
                     minimum: Int? = nil) -> [String: Any] {
        var prop: [String: Any] = ["type": kind]
        if let values { prop["enum"] = values }
        if let minimum { prop["minimum"] = minimum }
        if let description { prop["description"] = description }
        return prop
    }

    static func tool(_ name: String, _ description: String, _ properties: Properties = [:],
                     required: [String] = [], readOnly: Bool = false) -> [String: Any] {
        var schema: [String: Any] = ["type": "object", "properties": properties, "additionalProperties": false]
        if !required.isEmpty { schema["required"] = required }
        return ["name": name, "description": description, "inputSchema": schema,
                "annotations": ["readOnlyHint": readOnly, "destructiveHint": false,
                                "idempotentHint": readOnly, "openWorldHint": false]]
    }

    /// A tool scoped to one app: `app` is always required.
    static func appTool(_ name: String, _ description: String, _ properties: Properties,
                        required: [String] = [], readOnly: Bool = false) -> [String: Any] {
        let all = ["app": prop("string", "App name or bundle identifier")].merging(properties) { _, given in given }
        return tool(name, description, all, required: ["app"] + required, readOnly: readOnly)
    }

    /// An app tool that acts on the UI: it also takes `observe`.
    static func actionTool(_ name: String, _ description: String, _ properties: Properties,
                           required: [String] = []) -> [String: Any] {
        let observe = prop("boolean", "Also return the app's state after the action (an "
            + "accessibility diff, as get_app_state gives), which saves "
            + "calling get_app_state to look at the result")
        return appTool(name, description, properties.merging(["observe": observe]) { given, _ in given },
                       required: required)
    }

    public static let tools: [[String: Any]] = withBrowserTools([
        tool("list_apps",
             "List apps on this Mac: currently running apps plus those used in "
                + "the last 14 days, with usage counts.", readOnly: true),
        appTool("get_app_state",
                "Start an app use session if needed, then return the app's key window "
                    + "state: accessibility tree plus a screenshot. Must be called once per "
                    + "assistant turn before interacting with the app. Works on an app in the "
                    + "background and leaves it there; an app that is not running is launched, "
                    + "which brings it to the front.",
                ["app": prop("string", "App name, full app path, or unambiguous bundle identifier"),
                 "disable_diff": prop("boolean", "Return the full accessibility tree instead of a diff"),
                 "query": prop("string", "Only the elements whose line contains this text (any case), "
                               + "each with the elements it is inside. Reads the full tree."),
                 "max_elements": prop("integer", "At most this many elements. Reads the full tree.",
                                      minimum: 1)],
                readOnly: true),
        actionTool("click", "Click an element by index or by pixel coordinates from a screenshot.",
                   ["element_index": prop("string", "Element index to click"),
                    "x": prop("number", "X coordinate in screenshot pixels"),
                    "y": prop("number", "Y coordinate in screenshot pixels"),
                    "click_count": prop("integer", "Number of clicks. Defaults to 1"),
                    "mouse_button": prop("string", "Mouse button. Defaults to left",
                                         values: ["left", "right", "middle"])]),
        actionTool("type_text",
                   "Type literal text into the focused element. Newlines press Return. "
                    + "`method` says how: keys sends key presses, which only produce characters "
                    + "the current keyboard layout has (no CJK, emoji or accented letters) and "
                    + "pass through any active input method; paste goes through the clipboard, "
                    + "one paste per line; auto, the default, uses keys where they are reliable "
                    + "and paste otherwise. The result names the method that was used.",
                   ["text": prop("string", "Literal text to type"),
                    "method": prop("string", "How to deliver the text. Defaults to auto", values: Service.typeMethods)],
                   required: ["text"]),
        actionTool("paste",
                   "Insert text through the clipboard instead of typing it: much faster and "
                    + "more reliable for long or structured content. Requires a focused editable "
                    + "element that handles Command-V. `format` decides how the payload is "
                    + "interpreted: text is inserted verbatim, html is rendered as rich text, md "
                    + "is rendered as Markdown. The service swaps the clipboard for the duration "
                    + "of the paste and restores it afterwards.",
                   ["text": prop("string", "Text, HTML, or Markdown to paste, per format"),
                    "format": prop("string", "How to interpret text. Defaults to text", values: Service.pasteFormats)],
                   required: ["text"]),
        actionTool("press_key",
                   "Press a key or key combination on the keyboard, using xdotool syntax. "
                    + "Examples: \"a\", \"Return\", \"Tab\", \"super+c\", \"Up\", \"KP_0\".",
                   ["key": prop("string", "Key or key combination")], required: ["key"]),
        actionTool("scroll", "Scroll an element in a direction by a number of pages.",
                   ["element_index": prop("string", "Element index to scroll"),
                    "direction": prop("string", values: ["up", "down", "left", "right"]),
                    "pages": prop("number", "Pages to scroll. Defaults to 1")],
                   required: ["element_index", "direction"]),
        actionTool("drag", "Drag from one point to another using pixel coordinates.",
                   ["from_x": prop("number"), "from_y": prop("number"), "to_x": prop("number"), "to_y": prop("number")],
                   required: ["from_x", "from_y", "to_x", "to_y"]),
        actionTool("set_value", "Set the value of a settable accessibility element.",
                   ["element_index": prop("string", "Element index"), "value": prop("string", "Value to assign")],
                   required: ["element_index", "value"]),
        actionTool("select_text",
                   "Select text inside a text element, or place the caret before/after it. "
                    + "Use prefix/suffix to disambiguate repeated matches.",
                   ["element_index": prop("string", "Text element index"),
                    "text": prop("string", "Target text as shown in the tree"),
                    "prefix": prop("string"), "suffix": prop("string"),
                    "selection": prop("string", "Defaults to text", values: Service.selections)],
                   required: ["element_index", "text"]),
        actionTool("perform_secondary_action",
                   "Invoke a secondary accessibility action exposed by an element, such as "
                    + "expanding a disclosure row or showing a menu. The action name must come "
                    + "from the accessibility tree; do not guess.",
                   ["element_index": prop("string", "Element index"),
                    "action": prop("string", "Secondary accessibility action name")],
                   required: ["element_index", "action"]),
        tool("computer_use_status",
             "Report bridge health: service socket, Codex app, node_repl, policy mode.", readOnly: true),
        tool("frontmost_window",
             "Report which app and window is frontmost right now: bundle identifier, app "
                + "name and window title. Shows what the user is looking at, and whether an "
                + "app that has to be in front (see focus_app) already is.", readOnly: true),
        tool("focus_app",
             "Bring an app to the front (locally, via `open`, then verified against the "
                + "service). Not needed before every action: native apps are driven in the "
                + "background just as well. Use it for Electron and browser-based apps, whose "
                + "tree and screenshot only catch up once they are in front, before a "
                + "double-click or drag that is meant to select, and when an action fails with "
                + "frontmostApplicationChanged.",
             ["app": prop("string", "App name, full app path, or unambiguous bundle identifier")],
             required: ["app"]),
    ])

    public static var names: [String] { tools.compactMap { $0["name"] as? String } }
}

extension Service {
    static let mouseButtons = ["left": 0, "l": 0, "right": 1, "r": 1, "middle": 2, "m": 2]
    static let directions = ["up": "up", "u": "up", "down": "down", "d": "down",
                             "left": "left", "l": "left", "right": "right", "r": "right"]
    static let selections = ["text", "cursor_before", "cursor_after"]
    /// The service requires an explicit paste format and rejects anything else.
    static let pasteFormats = ["text", "md", "html"]
    /// How type_text delivers its text; "auto" picks one of the other two.
    static let typeMethods = ["auto", "keys", "paste"]

    typealias Tool = (Service) -> ([String: Any]) throws -> [String: Any]

    /// Every tool but `computer_use_status`, which answers even with a broken policy.
    static let handlers: [String: Tool] = [
        "list_apps": Service.listApps,
        "get_app_state": Service.getAppState,
        "click": Service.click,
        "type_text": Service.typeText,
        "paste": Service.paste,
        "press_key": Service.pressKey,
        "scroll": Service.scroll,
        "drag": Service.drag,
        "set_value": Service.setValue,
        "select_text": Service.selectText,
        "perform_secondary_action": Service.performSecondaryAction,
        "frontmost_window": Service.frontmostWindow,
        "focus_app": Service.focusApp,
    ].merging(browserHandlers) { app, _ in app }

    // MARK: arguments

    /// `str(value)` for what JSON can hold.
    static func string(_ value: Any?) -> String {
        switch JSON.kind(value) {
        case .string(let text): return text
        case .null: return "None"
        case .bool(let flag): return flag ? "True" : "False"
        default: return JSON.dumps(value)
        }
    }

    /// A number that is not a truth value, as a Double; nil for anything else.
    static func number(_ value: Any?) -> Double? {
        switch JSON.kind(value) {
        case .int(let whole): return Double(whole)
        case .double(let real): return real.isFinite ? real : nil
        default: return nil
        }
    }

    static func at(_ arguments: [String: Any]) throws -> [String: Any] {
        if let index = arguments["element_index"], !(index is NSNull), !string(index).isEmpty {
            return ["elementID": ["_0": string(index)]]
        }
        if let x = number(arguments["x"]), let y = number(arguments["y"]) {
            return ["coordinate": ["_0": [x, y]]]
        }
        throw EngineError.runtime("element_index, or both x and y, is required")
    }

    static func elementID(_ arguments: [String: Any]) throws -> String {
        guard let index = arguments["element_index"], !(index is NSNull), !string(index).isEmpty else {
            throw EngineError.runtime("element_index is required")
        }
        return string(index)
    }

    static func mouseButton(_ value: Any?) throws -> Int {
        guard let value, !(value is NSNull) else { return 0 }
        if case .int(let button) = JSON.kind(value), (0...2).contains(button) { return Int(button) }
        guard let button = mouseButtons[string(value).lowercased()] else {
            throw EngineError.runtime("mouse_button must be left, right, middle, l, r, or m")
        }
        return button
    }

    // MARK: actions

    func click(_ arguments: [String: Any]) throws -> [String: Any] {
        let (app, target) = try authorisedApp(arguments["app"])
        var count = 1
        if JSON.truthy(arguments["click_count"]) {
            switch JSON.kind(arguments["click_count"]) {
            case .int(let whole): count = Int(whole)
            case .double(let real): count = Int(real)
            default:
                guard let read = Int(Service.string(arguments["click_count"])) else {
                    throw EngineError.runtime("click_count must be a whole number")
                }
                count = read
            }
        }
        let action: [String: Any] = ["click": [
            "at": try Service.at(arguments), "clickCount": count,
            "mouseButton": try Service.mouseButton(arguments["mouse_button"]),
        ] as [String: Any]]
        return try act(app, target, action, "click", arguments)
    }

    func typeText(_ arguments: [String: Any]) throws -> [String: Any] {
        let (app, target) = try authorisedApp(arguments["app"])
        guard let given = arguments["text"] else { throw EngineError.runtime("text is required") }
        let text = Service.string(given)
        let method = (JSON.truthy(arguments["method"]) ? Service.string(arguments["method"]) : "auto").lowercased()
        guard Service.typeMethods.contains(method) else {
            throw EngineError.runtime("method must be auto, keys, or paste")
        }
        let used = method == "auto" ? Typing.method(for: text) : method
        var outcome: [String: Any] = ["method": used]
        if used == "keys" {
            try perform(app, target, ["type": ["_0": text]])
        } else {
            let left = try typeByPaste(app, target, text, fallBack: method == "auto")
            if !left.isEmpty {
                try perform(app, target, ["type": ["_0": left]])
                outcome = ["method": "keys", "fallback_from": "paste"]
            }
        }
        // Return may have submitted the field and emptied it: nothing to look for then.
        return acted(app, target, "type_text", ["type": ["_0": text]], arguments, outcome,
                     shows: text.unicodeScalars.contains("\n") ? nil : text)
    }

    /// Deliver `text` through the clipboard and return what is left for the keys.
    ///
    /// A newline stays a press of Return, as it is when typed, so each line is pasted
    /// on its own. When the app does not pick a paste up and `fallBack` is set, the
    /// rest is handed back if keys can produce it; otherwise the failure stands,
    /// because keys would silently drop every character the keyboard layout lacks.
    private func typeByPaste(_ app: String, _ target: Target, _ text: String, fallBack: Bool) throws -> String {
        let lines = text.replacingOccurrences(of: "\r\n", with: "\n").unicodeScalars
            .split(separator: "\n", omittingEmptySubsequences: false).map { String(String.UnicodeScalarView($0)) }
        for (position, line) in lines.enumerated() {
            if position > 0 { try perform(app, target, ["pressKey": ["_0": "Return"]]) }
            if line.isEmpty { continue }
            do {
                try perform(app, target, ["paste": ["text": line, "format": "text"]])
            } catch EngineError.runtime(let why) {
                let left = lines[position...].joined(separator: "\n")
                guard fallBack, Typing.pasteUnread(why), left.unicodeScalars.allSatisfy(\.isASCII) else {
                    throw EngineError.runtime(why)
                }
                log?("paste was not picked up; typing the rest with keys")
                return left
            }
        }
        return ""
    }

    func paste(_ arguments: [String: Any]) throws -> [String: Any] {
        let (app, target) = try authorisedApp(arguments["app"])
        guard let given = arguments["text"] else { throw EngineError.runtime("text is required") }
        let format = (JSON.truthy(arguments["format"]) ? Service.string(arguments["format"]) : "text").lowercased()
        guard Service.pasteFormats.contains(format) else {
            throw EngineError.runtime("format must be text, md, or html")
        }
        let text = Service.string(given)
        return try act(app, target, ["paste": ["text": text, "format": format]], "paste", arguments,
                       shows: format == "text" ? text : nil)
    }

    func pressKey(_ arguments: [String: Any]) throws -> [String: Any] {
        let (app, target) = try authorisedApp(arguments["app"])
        let key = JSON.truthy(arguments["key"]) ? Service.string(arguments["key"]) : ""
        guard !key.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            throw EngineError.runtime("key is required")
        }
        return try act(app, target, ["pressKey": ["_0": key]], "press_key", arguments)
    }

    func scroll(_ arguments: [String: Any]) throws -> [String: Any] {
        let (app, target) = try authorisedApp(arguments["app"])
        let named = JSON.truthy(arguments["direction"]) ? Service.string(arguments["direction"]).lowercased() : ""
        guard let direction = Service.directions[named] else {
            throw EngineError.runtime("direction must be up, down, left, or right")
        }
        var pages = 1.0
        if let given = arguments["pages"], !(given is NSNull) {
            guard let read = Service.number(given) ?? Double(Service.string(given)) else {
                throw EngineError.runtime("pages must be a number")
            }
            pages = read
        }
        guard pages > 0 else { throw EngineError.runtime("pages must be > 0") }
        let action: [String: Any] = ["scroll": [
            "at": try Service.at(arguments), "direction": direction, "pages": pages,
        ] as [String: Any]]
        return try act(app, target, action, "scroll", arguments)
    }

    func drag(_ arguments: [String: Any]) throws -> [String: Any] {
        let (app, target) = try authorisedApp(arguments["app"])
        var points: [String: Double] = [:]
        for key in ["from_x", "from_y", "to_x", "to_y"] {
            guard let value = Service.number(arguments[key]) else {
                throw EngineError.runtime("\(key) must be a finite number")
            }
            points[key] = value
        }
        let action: [String: Any] = ["drag": ["from": [points["from_x"]!, points["from_y"]!],
                                              "to": [points["to_x"]!, points["to_y"]!]]]
        return try act(app, target, action, "drag", arguments)
    }

    func setValue(_ arguments: [String: Any]) throws -> [String: Any] {
        let (app, target) = try authorisedApp(arguments["app"])
        let element = try Service.elementID(arguments)
        let value = arguments["value"].map(Service.string) ?? ""
        return try act(app, target, ["setValue": ["elementID": element, "value": value]], "set_value", arguments,
                       shows: value, element: element)
    }

    func selectText(_ arguments: [String: Any]) throws -> [String: Any] {
        let (app, target) = try authorisedApp(arguments["app"])
        let selection = JSON.truthy(arguments["selection"]) ? Service.string(arguments["selection"]) : "text"
        guard Service.selections.contains(selection) else {
            throw EngineError.runtime("selection must be text, cursor_before, or cursor_after")
        }
        var select: [String: Any] = [
            "elementID": try Service.elementID(arguments),
            "text": arguments["text"].map(Service.string) ?? "",
            "selection": selection,
        ]
        for key in ["prefix", "suffix"] {
            if let given = arguments[key], !(given is NSNull) { select[key] = Service.string(given) }
        }
        return try act(app, target, ["selectText": select], "select_text", arguments)
    }

    func performSecondaryAction(_ arguments: [String: Any]) throws -> [String: Any] {
        let (app, target) = try authorisedApp(arguments["app"])
        let name = JSON.truthy(arguments["action"]) ? Service.string(arguments["action"]) : ""
        guard !name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            throw EngineError.runtime("action is required")
        }
        let action: [String: Any] = ["performSecondaryAction": [
            "action": name, "elementID": try Service.elementID(arguments),
        ]]
        return try act(app, target, action, "perform_secondary_action", arguments)
    }

    // MARK: window focus

    private func frontmost(timeout: TimeInterval = 60) throws -> [String: Any] {
        try call(Request.frontmostWindow, [:], timeout: timeout) as? [String: Any] ?? [:]
    }

    /// Which window the service would act on right now.
    func frontmostWindow(_ arguments: [String: Any]) throws -> [String: Any] {
        let result = try frontmost()
        Audit.write(policy, ["event": "frontmost_window", "app": result["bundleIdentifier"] ?? NSNull()])
        var shown: [String: Any] = [:]
        for key in ["bundleIdentifier", "name", "windowTitle"] { shown[key] = result[key] ?? NSNull() }
        return json(shown)
    }

    /// `open` with these arguments and this environment. A seam: the self-test looks
    /// at what it is handed and starts nothing.
    static var opener: ([String], [String: String]) -> Shell.Launch = { arguments, environment in
        Shell.launch(["/usr/bin/open"] + arguments, timeout: 30, keepError: true, environment: environment)
    }

    /// Raise an app's window locally; no service request can do this.
    func focusApp(_ arguments: [String: Any]) throws -> [String: Any] {
        let (_, target) = try authorisedApp(arguments["app"])
        let bundle = target.bundleID, path = target.appPath ?? ""
        guard !(bundle.isEmpty && path.isEmpty) else {
            throw EngineError.runtime("could not focus \(target.displayName): no bundle identifier or app path")
        }
        let how = bundle.isEmpty ? ["-a", path] : ["-b", bundle]
        // `open` may start the app, and the app then has what `open` had: the plain
        // environment, not this process's.
        switch Service.opener(how, Shell.plainEnvironment()) {
        case .timedOut: throw EngineError.runtime("focusing \(target.displayName) timed out")
        case .failed: throw EngineError.runtime("could not focus \(target.displayName) (\(how[1])): open did not start")
        case .finished(let done):
            if done.status != 0 {
                let detail = done.err.trimmingCharacters(in: .whitespacesAndNewlines)
                throw EngineError.runtime("could not focus \(target.displayName) (\(how[1])): "
                    + (detail.isEmpty ? "open exited with status \(done.status)" : detail))
            }
        }
        let front = frontmostBundle(bundle)
        Audit.write(policy, ["event": "action", "tool": "focus_app", "app": bundle])
        return json([
            "ok": true, "tool": "focus_app", "app": bundle.isEmpty ? path : bundle,
            "frontmost": front ?? NSNull(),
            "focused": bundle.isEmpty ? NSNull() as Any : (front == bundle) as Any,
        ] as [String: Any])
    }

    /// Wait briefly for the app to actually reach the front, as the service sees it.
    private func frontmostBundle(_ bundle: String, attempts: Int = 10) -> String? {
        var current: String?
        for _ in 0..<max(1, attempts) {
            usleep(200_000)
            do {
                current = try frontmost(timeout: 30)["bundleIdentifier"] as? String
            } catch {
                log?("could not verify focus: \(message(of: error))")
                return nil
            }
            if bundle.isEmpty || current == bundle { break }
        }
        return current
    }

    // MARK: sending an action

    private func act(_ app: String, _ target: Target, _ action: [String: Any], _ tool: String,
                     _ arguments: [String: Any], shows: String? = nil, element: String? = nil) throws -> [String: Any] {
        try perform(app, target, action)
        return acted(app, target, tool, action, arguments, [:], shows: shows, element: element)
    }

    /// Send one action, opening the app's session first if the service wants one.
    func perform(_ app: String, _ target: Target, _ action: [String: Any]) throws {
        let shown = Authorization.deniedHosts(policy, shownDenied[target.bundleID])
        if !shown.isEmpty {
            throw EngineError.denied("\(target.displayName) was last seen showing \(shown.joined(separator: ", ")), "
                + "which is on the browser deny list (\(Config.policyPath())). Nothing is done in it until "
                + "get_app_state finds another page in front.")
        }
        let payload: [String: Any] = ["app": app, "action": action]
        do {
            _ = try call(Request.performAction, payload, timeout: 180)
        } catch EngineError.runtime(let why) where Typing.needsSession(why) {
            log?("no active session; opening one for \(target.bundleID)")
            _ = try call(Request.getSkyshot, ["app": app], timeout: 180)
            _ = try call(Request.performAction, payload, timeout: 180)
        }
    }

    /// Audit a finished action and answer it, with the new state under `observe`.
    ///
    /// `shows` is text the action should have left in the focused element (or in
    /// `element`). The state is only read when it is also returned: every read moves
    /// the baseline of the next diff, so a silent one would hide the action's effect
    /// from the caller's next get_app_state.
    func acted(_ app: String, _ target: Target, _ tool: String, _ action: [String: Any], _ arguments: [String: Any],
               _ outcome: [String: Any], shows: String? = nil, element: String? = nil) -> [String: Any] {
        var record = outcome
        record["event"] = "action"
        record["tool"] = tool
        record["app"] = target.bundleID
        record["arguments"] = Typing.redacted(tool, action)
        Audit.write(policy, record)
        var answer: [String: Any] = ["ok": true, "tool": tool, "app": target.bundleID]
        answer.merge(outcome) { _, given in given }
        guard JSON.truthy(arguments["observe"]) else { return text(JSON.dumps(answer, ensureASCII: true)) }
        var state: [[String: Any]]
        do {
            let rendered = try renderState(target, try call(Request.getSkyshot, ["app": app], timeout: 180))
            state = rendered["content"] as? [[String: Any]] ?? []
            if let verified = StateText.shows((state.first?["text"] as? String) ?? "", shows, element: element) {
                answer["verified"] = verified
            }
        } catch {
            // The action went through; failing here would invite doing it twice.
            state = [["type": "text", "text": "[state unavailable: \(message(of: error))]"]]
        }
        return ["content": [["type": "text", "text": JSON.dumps(answer, ensureASCII: true)]] + state]
    }
}

/// How text reaches an app, and what the service says when it does not.
enum Typing {
    /// The service refuses actions until a state read has opened a session. It words
    /// this differently from build to build (-10011 noActiveSession, or a message
    /// telling the caller to run get_app_state first), so both are matched.
    static let sessionHints = ["noactivesession", "-10011", "is not active for",
                               "must call `get_app_state`", "call get_app_state"]

    static func needsSession(_ message: String) -> Bool {
        let lowered = message.lowercased()
        return sessionHints.contains { lowered.contains($0) }
    }

    /// The service's complaint when the target app never took the clipboard.
    static func pasteUnread(_ message: String) -> Bool { message.lowercased().contains("read the clipboard") }

    /// What goes into the audit log for an action: never the text that was typed.
    static func redacted(_ tool: String, _ action: [String: Any]) -> Any {
        guard ["type_text", "paste", "set_value", "select_text"].contains(tool) else { return action }
        return ["redacted": true, "length": JSON.dumps(action, ensureASCII: true).count] as [String: Any]
    }

    /// `keys` or `paste`: what type_text's `auto` uses for this text.
    ///
    /// Key presses only produce what the current keyboard layout has, so the service
    /// drops CJK, emoji and accented letters under every input source. With an input
    /// method active (Pinyin, Kana, …) ASCII punctuation is at risk too, because the
    /// method gets the keys first. Letters, digits and spaces arrive either way.
    static func method(for text: String, asciiKeyboard: () -> Bool = Typing.asciiKeyboard) -> String {
        let scalars = text.unicodeScalars
        guard scalars.allSatisfy(\.isASCII) else { return "paste" }
        let plain = scalars.allSatisfy { scalar in
            (scalar.value >= 48 && scalar.value <= 57) || (scalar.value >= 65 && scalar.value <= 90)
                || (scalar.value >= 97 && scalar.value <= 122) || " \t\r\n".unicodeScalars.contains(scalar)
        }
        return plain || asciiKeyboard() ? "keys" : "paste"
    }

    private static var keyboard = (ascii: false, until: 0.0)
    /// What a test says the keyboard is, in place of asking the system.
    static var keyboardGiven: Bool?

    /// True when a plain keyboard layout is selected, not an input method. Asked of
    /// the system at most every three seconds: the selection changes when the user
    /// switches it, not between two calls of a tool.
    static func asciiKeyboard() -> Bool {
        if let keyboardGiven { return keyboardGiven }
        let now = ProcessInfo.processInfo.systemUptime
        if now >= keyboard.until { keyboard = (readASCIIKeyboard(), now + 3) }
        return keyboard.ascii
    }

    /// Read the selected input sources from the HIToolbox preferences, which follow
    /// the input menu at once. Unreadable counts as an input method: that costs a
    /// paste, the other mistake costs characters.
    static func readASCIIKeyboard() -> Bool {
        guard let exported = Shell.run(["/usr/bin/defaults", "export", "com.apple.HIToolbox", "-"], timeout: 5)?.out
        else { return false }
        return asciiKeyboard(in: Data(exported.utf8))
    }

    static func asciiKeyboard(in exported: Data) -> Bool {
        guard let held = try? PropertyListSerialization.propertyList(from: exported, format: nil) as? [String: Any]
        else { return false }
        let kinds = (held["AppleSelectedInputSources"] as? [Any] ?? [])
            .compactMap { ($0 as? [String: Any])?["InputSourceKind"] as? String }
        return kinds.contains("Keyboard Layout")
            && !kinds.contains { $0 == "Input Mode" || $0 == "Keyboard Input Method" }
    }
}

extension StateText {
    /// Whether a rendered state has `shows` in the focused element, or in `element`.
    /// nil when there is nothing to look for or the state does not list that element
    /// (a diff leaves unchanged ones out), so false always means it was looked at.
    static func shows(_ state: String, _ shows: String?, element: String? = nil) -> Bool? {
        guard let shows, !shows.isEmpty else { return nil }
        let wanted = element.map { Scalars(($0 + " ").unicodeScalars) }
        let lines = state.unicodeScalars.split(separator: newline, omittingEmptySubsequences: false).map(Scalars.init)
        let own = lines.filter { line in
            guard let wanted else { return line.starts(with: focused) }
            // Its line in the tree or diff, or its repeat as the focused element.
            if line.starts(with: focused), line.dropFirst(focused.count).starts(with: wanted) { return true }
            var rest = line[...]
            if let first = rest.first, first == "~" || first == "+" { rest = rest.dropFirst() }
            while rest.first == "\t" { rest = rest.dropFirst() }
            return rest.starts(with: wanted)
        }
        if own.isEmpty { return nil }
        let needle = escaped(Scalars(shows.unicodeScalars))
        return own.contains { find($0, needle) != nil }
    }
}
