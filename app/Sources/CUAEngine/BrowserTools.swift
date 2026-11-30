import Foundation

extension Catalogue {
    /// The seven browser tools, in the Python engine's words and order.
    static let browserTools: [[String: Any]] = [
        tool("browser_status",
             "Report the Chrome plugin runtime and the extension host the browser tools "
                + "talk to (backend type/family/name, capabilities, held tabs), plus the browser "
                + "policy: which sites may be read and which may be driven.", readOnly: true),
        tool("browser_tabs",
             "List the user's open top-level browser tabs (id, title, url, tab group) "
                + "without claiming them. Only tabs on sites the browser policy lets you read "
                + "are listed; the others are just counted in `hidden`.", readOnly: true),
        tool("browser_tab_context",
             "Read an open tab's title, url and visible page text (up to 40,000 "
                + "characters). Needs read access to the tab's site; the tab is claimed only "
                + "for the duration of the read.",
             ["tab_id": prop("string", "Tab id from browser_tabs")], required: ["tab_id"], readOnly: true),
        tool("browser_claim_tab",
             "Claim an open tab and hold it for this server until browser_release runs, so "
                + "later calls do not re-claim it. Needs write access to the tab's site. MCP "
                + "only: a CLI call exits at once, so use browser_navigate / browser_click there.",
             ["tab_id": prop("string", "Tab id from browser_tabs")], required: ["tab_id"]),
        tool("browser_release",
             "Release every tab this server claimed, ending the browser session. Call it "
                + "when finished with a tab claimed by browser_claim_tab. Never blocked by policy."),
        tool("browser_navigate",
             "Load an http(s) URL in an open tab and wait for it to finish loading. Needs "
                + "write access to both the tab's current site and the destination. Claims the "
                + "tab for the duration of the call unless browser_claim_tab already holds it. "
                + "If it ends on a site you may not read, only that site is returned.",
             ["tab_id": prop("string", "Tab id from browser_tabs"),
              "url": prop("string", "Absolute http(s) URL to load")],
             required: ["tab_id", "url"]),
        tool("browser_click",
             "Click the first element matching a CSS selector in an open tab, after "
                + "scrolling it into view. Needs write access to the tab's site. Claims the tab "
                + "for the duration of the call unless browser_claim_tab already holds it.",
             ["tab_id": prop("string", "Tab id from browser_tabs"),
              "selector": prop("string", "CSS selector, e.g. '#submit' or 'a.more'")],
             required: ["tab_id", "selector"]),
    ]

    /// The catalogue with the browser tools where the Python engine lists them: after
    /// computer_use_status.
    static func withBrowserTools(_ tools: [[String: Any]]) -> [[String: Any]] {
        guard let status = tools.firstIndex(where: { $0["name"] as? String == "computer_use_status" }) else {
            return tools + browserTools
        }
        return Array(tools[...status]) + browserTools + Array(tools[(status + 1)...])
    }
}

/// The browser tools.
///
/// The service knows nothing about browsers, so only the policy's `browser` section
/// applies, judged per site from the tab's own url: "read" for page text, "write"
/// for claiming, clicking and navigating.
extension Service {
    static let browserHandlers: [String: Tool] = [
        "browser_status": browserTool("browser_status", Service.browserStatus),
        "browser_tabs": browserTool("browser_tabs", Service.browserTabs),
        "browser_tab_context": browserTool("browser_tab_context", Service.browserTabContext),
        "browser_claim_tab": browserTool("browser_claim_tab", Service.browserClaimTab),
        "browser_release": browserTool("browser_release", Service.browserRelease),
        "browser_navigate": browserTool("browser_navigate", Service.browserNavigate),
        "browser_click": browserTool("browser_click", Service.browserClick),
    ]

    /// A tab the host listed without an id.
    private struct TabWithoutID: Error {}

    /// A browser tool as the rest calls it: what the browser side refused leaves as
    /// a plain failure, in the words it was refused in.
    private static func browserTool(_ name: String, _ tool: @escaping Tool) -> Tool {
        { service in
            { arguments in
                do {
                    return try tool(service)(arguments)
                } catch let failure as BrowserError {
                    throw EngineError.runtime(failure.message)
                } catch is TabWithoutID {
                    // The Python engine trips over the missing key and answers with the
                    // exception; a caller reads the same from this one.
                    service.log?("unexpected failure in \(name): KeyError('id')")
                    Audit.write(service.policy, ["event": "refused", "tool": name, "app": arguments["app"] ?? NSNull(),
                                                 "reason": "KeyError('id')"])
                    return service.failure("Computer Use failed: 'id'")
                }
            }
        }
    }

    /// The id the host gave a tab, which is what a call on the tab goes by.
    private func id(of tab: [String: Any]) throws -> Any {
        guard let id = tab["id"] else { throw TabWithoutID() }
        return id
    }

    func browserClient() -> BrowserClient {
        if let browser { return browser }
        let made = HostClient(log: log)
        browser = made
        return made
    }

    /// Release held browser tabs and stop the browser's kernel.
    func closeBrowser() {
        browser?.close()
        browser = nil
    }

    /// An argument that must be there and say something.
    static func required(_ arguments: [String: Any], _ key: String) throws -> Any {
        guard let value = arguments[key], !(value is NSNull), !PythonText.strip(PythonText.str(value)).isEmpty else {
            throw EngineError.runtime("\(key) is required")
        }
        return value
    }

    /// The user's open tab with this id; its url is what the policy judges.
    private func browserTab(_ id: Any) throws -> [String: Any] {
        try Authorization.requireBrowser(policy)
        let wanted = PythonText.strip(PythonText.str(id))
        if let tab = try browserClient().tabs().first(where: { PythonText.equals(PythonText.str($0["id"]), wanted) }) {
            return tab
        }
        throw EngineError.runtime("no open browser tab has that id; call browser_tabs for current ids")
    }

    /// (the tab, its host) for arguments["tab_id"], once `level` access to its site is allowed.
    private func authorisedTab(_ arguments: [String: Any], _ level: String) throws -> ([String: Any], String) {
        let tab = try browserTab(try Service.required(arguments, "tab_id"))
        return (tab, try Authorization.authorizeBrowser(&policy, level, tab["url"]))
    }

    func browserStatus(_ arguments: [String: Any]) throws -> [String: Any] {
        let enabled = Authorization.browserEnabled(policy)
        var info: [String: Any] = [
            "plugin": Browser.pluginPaths()?.source ?? "(not installed)",
            "extensionHosts": Browser.hostSockets().map(PosixPath.basename),
            "policy": ["read": policy.browserRead, "write": policy.browserWrite, "deny": policy.browserDeny,
                       "mode": policy.mode, "enabled": enabled] as [String: Any],
        ]
        guard enabled else { return json(info) }
        do {
            info["backend"] = try browserClient().info()
            info["heldTabs"] = browserClient().heldTabs()
        } catch let failure as BrowserError {
            info["backend"] = NSNull()
            info["hint"] = failure.message
        }
        return json(info)
    }

    func browserTabs(_ arguments: [String: Any]) throws -> [String: Any] {
        try Authorization.requireBrowser(policy)
        let (shown, hidden) = Authorization.readableTabs(policy, try browserClient().tabs())
        auditBrowser("browser_tabs")
        var listing: [String: Any] = ["tabs": Service.renderTabs(shown), "hidden": hidden]
        if hidden > 0 {
            listing["hint"] = "\(hidden) tab(s) are on sites the browser policy does not let you "
                + "read; the user can add those sites to \"browser\" -> \"read\" "
                + "in \(Config.policyPath())."
        }
        return json(listing)
    }

    /// The user's tabs, trimmed to what a caller needs to pick one.
    static func renderTabs(_ tabs: [[String: Any]]) -> [[String: Any]] {
        tabs.compactMap { tab in
            var entry: [String: Any] = [:]
            for key in ["id", "title", "url", "tabGroup", "lastOpened"] {
                if let value = tab[key], !(value is NSNull) { entry[key] = value }
            }
            return entry.isEmpty ? nil : entry
        }
    }

    func browserTabContext(_ arguments: [String: Any]) throws -> [String: Any] {
        let (tab, host) = try authorisedTab(arguments, "read")
        let context = try browserClient().tabContext(try id(of: tab), expectedURL: tab["url"])
        if Authorization.urlHost(context["url"]) != host {
            // The page moved on since browser_tabs: its new site must be readable too.
            _ = try Authorization.authorizeBrowser(&policy, "read", context["url"])
        }
        auditBrowser("browser_tab_context", tab, host)
        return json(context)
    }

    func browserClaimTab(_ arguments: [String: Any]) throws -> [String: Any] {
        if oneShot {
            throw EngineError.runtime("browser_claim_tab needs a long-running MCP server: a CLI call "
                + "exits right away and has to release the tab again. Use "
                + "browser_navigate / browser_click, which claim and release "
                + "within one call.")
        }
        let (tab, host) = try authorisedTab(arguments, "write")
        var claimed = try browserClient().claimTab(try id(of: tab))
        claimed["url"] = tab["url"] ?? NSNull()
        claimed["title"] = tab["title"] ?? NSNull()
        auditBrowser("browser_claim_tab", tab, host)
        return json(claimed)
    }

    /// Never gated: a tightened policy must not be able to strand a claimed tab.
    func browserRelease(_ arguments: [String: Any]) throws -> [String: Any] {
        let released = try browser?.release() ?? []
        auditBrowser("browser_release")
        return json(["released": released])
    }

    func browserNavigate(_ arguments: [String: Any]) throws -> [String: Any] {
        let url = PythonText.strip(PythonText.str(try Service.required(arguments, "url")))
        let dest = Authorization.urlHost(url)
        guard !dest.isEmpty else {
            throw EngineError.runtime("url must be an absolute http(s) URL")
        }
        let tab = try browserTab(try Service.required(arguments, "tab_id"))
        if dest.unicodeScalars.contains("*") {
            _ = try Authorization.authorizeBrowser(&policy, "write", url)
        }
        if !Authorization.urlHost(tab["url"]).isEmpty {  // a blank page has nothing to lose
            _ = try Authorization.authorizeBrowser(&policy, "write", tab["url"])
        }
        let host = try Authorization.authorizeBrowser(&policy, "write", url)
        var landed = try browserClient().navigate(try id(of: tab), url)
        let reached = Authorization.urlHost(landed["url"])
        if Authorization.browserAllowed(policy, "read", reached) != true {
            // Redirected to a site we may not read: name the site only. A full address can
            // carry a token (a sign-in callback's code), which browser_tabs and the audit
            // keep back as well.
            landed["title"] = nil
            landed["url"] = nil
            landed["host"] = reached
            landed["hint"] = "It landed on a page the browser policy does not let you read, so "
                + "only its site is shown; the user can allow that site under "
                + "\"browser\" -> \"read\" in \(Config.policyPath())."
        }
        auditBrowser("browser_navigate", tab, host)
        return json(landed)
    }

    func browserClick(_ arguments: [String: Any]) throws -> [String: Any] {
        let selector = try Service.required(arguments, "selector")
        let (tab, host) = try authorisedTab(arguments, "write")
        let outcome = try browserClient().click(try id(of: tab), selector, host: host)
        auditBrowser("browser_click", tab, host)
        return json(outcome)
    }

    /// Tab id and site only: a full url can carry tokens and secrets in its query.
    private func auditBrowser(_ tool: String, _ tab: [String: Any]? = nil, _ host: String? = nil) {
        Audit.write(policy, ["event": "browser_action", "tool": tool, "tab": tab?["id"] ?? NSNull(),
                             "host": host ?? NSNull()])
    }
}
