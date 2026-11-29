import Foundation

/// The JavaScript kernel the browser client talks through: `node_repl`, or whatever
/// a test puts in its place.
protocol BrowserKernel: AnyObject {
    func alive() -> Bool
    /// Run JavaScript in the kernel and return whatever it wrote.
    func eval(_ code: String, timeout: TimeInterval, title: String) throws -> String
    func close()
    /// `close()` for when a signal ends the process.
    func stopNow()
}

extension NodeRepl: BrowserKernel {}

/// What the browser tools ask of a browser. `HostClient` is the one that reaches a
/// real browser; a test hands the tools another, so that nothing does.
///
/// A tab is named by the id `tabs()` gave it, as the JSON value it came as. Every
/// call throws `BrowserError` for what the browser side refuses or lacks, and
/// `EngineError` for a kernel that failed.
protocol BrowserClient: AnyObject {
    /// Backend info: type, family, name, capabilities, extension instance.
    func info() throws -> [String: Any]
    /// The ids of the tabs held by `claimTab`, in order.
    func heldTabs() -> [Any]
    /// The user's open top-level tabs, without claiming them.
    func tabs() throws -> [[String: Any]]
    /// Title, url and up to `Browser.textLimit` characters of page text for one tab.
    func tabContext(_ tab: Any?, expectedURL: Any?) throws -> [String: Any]
    /// Claim a tab and keep it for later calls, until `release()` runs.
    func claimTab(_ tab: Any?) throws -> [String: Any]
    /// End the held session: every tab claimed by `claimTab` is released.
    func release() throws -> [Any]
    /// Load `url` in a tab and wait for the load event.
    func navigate(_ tab: Any?, _ url: Any?) throws -> [String: Any]
    /// Click the first element matching a CSS selector in a tab. With `host`, the
    /// click only happens while the page is still on that host.
    func click(_ tab: Any?, _ selector: Any?, host: String?) throws -> [String: Any]
    /// Release what is held and stop the kernel.
    func close()
    /// `close()` for when a signal ends the process while a call may be under way.
    func abandon()
}

/// Browser client that speaks to the extension host through node_repl.
///
/// The host checks the code signature of whoever connects, so a plain socket of ours
/// is accepted and then dropped; `node_repl` (signed by OpenAI, the same hop the
/// Computer Use socket needs) is accepted. The helpers are installed once per kernel:
/// they keep one connection, frame each request as a 4-byte little-endian length and
/// JSON, and add the session envelope the plugin itself sends.
///
/// Methods used: `getInfo`, `getUserTabs`, `claimUserTab`, `attach` / `detach`,
/// `executeCdp` (page text, navigation and clicks all go through CDP) and
/// `turnEnded`, the only call that releases a claim. Which sites may be read or
/// driven is decided by the caller.
///
/// The host is started on demand by the browser and started again while the
/// extension's service worker is suspended, so connection errors are tried again.
final class HostClient: BrowserClient {
    /// The JavaScript put into the kernel: the Python engine's `HostClient.HELPERS`,
    /// byte for byte.
    static let helpers = String(decoding: PackageResources.browser_host_js, as: UTF8.self)

    /// How a kernel is started. A variable so that a test can hand over one that
    /// answers from a list: no test may start a kernel that reaches a real host.
    static var startKernel: (Service.Log?) throws -> BrowserKernel = { try NodeRepl(log: $0).start() }
    /// Waiting, the time, and the making of session ids, for the same reason: a test
    /// neither waits nor meets ids it cannot foresee.
    static var sleep: (TimeInterval) -> Void = { Thread.sleep(forTimeInterval: $0) }
    static var clock: () -> TimeInterval = { Date().timeIntervalSince1970 }
    static var identifier: () -> String = { UUID().uuidString.lowercased() }

    /// The two ids the extension books a tab claim under.
    struct Session: Equatable {
        let session: String
        let turn: String
    }

    private let log: Service.Log?
    private let timeout: TimeInterval
    private var ready = false
    private var backend: [String: Any]?
    // What a signal's thread may look at while a call is under way sits behind a lock.
    private let guarded = NSLock()
    private var heldSession: (ids: Session, tabs: Set<TabID>)?
    private var currentSession: Session?
    private var currentKernel: BrowserKernel?

    init(log: Service.Log? = nil, timeout: TimeInterval = 120) {
        self.log = log
        self.timeout = timeout
    }

    private func locked<Value>(_ body: () -> Value) -> Value {
        guarded.lock()
        defer { guarded.unlock() }
        return body()
    }

    private var held: (ids: Session, tabs: Set<TabID>)? {
        get { locked { heldSession } }
        set { locked { heldSession = newValue } }
    }

    private var session: Session? {
        get { locked { currentSession } }
        set { locked { currentSession = newValue } }
    }

    private var kernel: BrowserKernel? {
        get { locked { currentKernel } }
        set { locked { currentKernel = newValue } }
    }

    private func text(of error: Error) -> String {
        if let failure = error as? BrowserError { return failure.message }
        return Browser.kernelErrorMessage(error)
    }

    // MARK: the kernel

    /// The node_repl kernel, with the helpers installed; started again when it died.
    private func liveKernel() throws -> BrowserKernel {
        if let kernel, kernel.alive() { return kernel }
        let started: BrowserKernel
        do {
            started = try HostClient.startKernel(log)
        } catch let failure as BrowserError {
            throw failure
        } catch {
            throw EngineError.runtime(Browser.kernelErrorMessage(error))
        }
        let said: String
        do {
            said = try started.eval(HostClient.helpers, timeout: 60, title: "browser helpers")
        } catch {
            // One that did not take the helpers is not left running behind the error.
            started.close()
            throw EngineError.runtime(Browser.kernelErrorMessage(error))
        }
        guard said.contains("helpers-ready") else {
            started.close()
            throw BrowserError("could not install the browser helpers in node_repl")
        }
        kernel = started
        ready = false
        backend = nil
        return started
    }

    func close() {
        // Never leave a claimed tab behind: the extension only releases on turn end.
        if held != nil {
            do { _ = try release() } catch { log?("could not release held tabs on close: \(text(of: error))") }
        }
        kernel?.close()
        kernel = nil
        ready = false
        backend = nil
    }

    /// A signal's thread cannot wait for the call under way, and must not walk into
    /// what that call is changing. So the held tabs are released by what was noted of
    /// them, each step tried once, and the kernel is stopped.
    func abandon() {
        let (kernel, held) = locked { (currentKernel, heldSession) }
        guard let kernel else { return }
        if let held, kernel.alive() {
            var steps = [(HostClient.sessionCode(held.ids), "browser session")]
            steps += held.tabs.sorted().map {
                (HostClient.callCode("detach", HostClient.tabParams($0), 20000), "browser host")
            }
            steps.append((HostClient.callCode("turnEnded", HostClient.sessionParams(held.ids), 20000), "browser host"))
            for (code, title) in steps { _ = try? kernel.eval(code, timeout: 30, title: title) }
        }
        kernel.stopNow()
    }

    private func evaluate(_ body: String, timeout: TimeInterval? = nil) throws -> Any? {
        let live = try liveKernel()
        let out: String
        do {
            out = try live.eval(body, timeout: timeout ?? self.timeout, title: "browser host")
        } catch let failure as BrowserError {
            throw failure
        } catch {
            throw EngineError.runtime(Browser.kernelErrorMessage(error))
        }
        return Browser.jsonReply(out)
    }

    /// Connect to a live extension host, once per kernel.
    private func ensure() throws -> [String: Any] {
        if ready, let backend, !backend.isEmpty { return backend }
        let candidates = Browser.hostSockets()
        let opened = candidates.isEmpty ? nil : try evaluate(HostClient.openCode(candidates))
        guard let opened = opened as? [String: Any], !opened.isEmpty else { throw BrowserError(Browser.hostHint) }
        let found = opened["info"] as? [String: Any] ?? [:]
        ready = true
        backend = found
        return found
    }

    // MARK: what the kernel is told

    static func openCode(_ candidates: [String]) -> String {
        "nodeRepl.write(JSON.stringify(await __cuaHostOpen(\(JSON.dumps(candidates, ensureASCII: true)))))"
    }

    static func callCode(_ method: String, _ params: OrderedJSON, _ timeoutMS: Int) -> String {
        "nodeRepl.write(JSON.stringify(await __cuaHostCall(\(JSON.literal(method)), \(Browser.dumps(params)), "
            + "\(timeoutMS))))"
    }

    static func sessionCode(_ ids: Session) -> String {
        "globalThis.__cuaHost.session.session_id = \(JSON.literal(ids.session));"
            + " globalThis.__cuaHost.session.turn_id = \(JSON.literal(ids.turn));"
    }

    static func tabParams(_ tab: TabID) -> OrderedJSON { .object([("tabId", tab.ordered)]) }

    /// The extension (1.26.1120 on) refuses `attach` without a network policy. No constraints
    /// means no blocking in the browser, as before; which sites may be used is still decided
    /// by `Authorization`. Python: `ATTACH_NETWORK_POLICY`.
    static func attachParams(_ tab: TabID) -> OrderedJSON {
        .object([("tabId", tab.ordered), ("networkPolicy", .object([("constraints", .array([]))]))])
    }

    static func sessionParams(_ ids: Session) -> OrderedJSON {
        .object([("session_id", .string(ids.session)), ("turn_id", .string(ids.turn))])
    }

    static func cdpParams(_ tab: TabID, _ method: String, _ command: OrderedJSON) -> OrderedJSON {
        .object([("target", tabParams(tab)), ("method", .string(method)), ("commandParams", command)])
    }

    /// What reads a page: its title, its address and the start of its text.
    static func contextExpression() -> String {
        "(() => { const raw = (document.body && (document.body.innerText"
            + " || document.body.textContent)) || ''; let i = 0, n = 0;"
            + " while (i < raw.length && n < \(Browser.textLimit)) {"
            + " i += raw.codePointAt(i) > 0xFFFF ? 2 : 1; n += 1; }"
            + " return JSON.stringify({title: document.title, url: location.href,"
            + " text: raw.slice(0, i), truncated: i < raw.length}); })()"
    }

    static let stateExpression = "JSON.stringify({state: document.readyState, "
        + "title: document.title, url: location.href})"

    /// What clicks the first element matching `selector`, on `host` only when one is given.
    static func clickExpression(_ selector: String, host: String?) -> String {
        "(() => { const host = \(host.map(JSON.literal) ?? "null");"
            + " if (host !== null"
            + " && location.hostname.toLowerCase().replace(/^\\[(.*)\\]$/, '$1').replace(/\\.+$/, '') !== host)"
            + " return JSON.stringify({found: false, error: 'the page moved to another"
            + " site before the click'});"
            + " const el = document.querySelector(\(JSON.literal(selector)));"
            + " if (!el) return JSON.stringify({found: false});"
            + " el.scrollIntoView({block: 'center'}); el.click();"
            + " return JSON.stringify({found: true, tag: el.tagName,"
            + " text: (el.innerText || el.value || '').slice(0, 120)}); })()"
    }

    // MARK: host calls

    /// One host call, tried again while the connection is merely flapping.
    ///
    /// With the extension's side panel closed its service worker gets suspended and
    /// the native host is started over and over (a fresh socket every few seconds),
    /// so a call can land on a host that is already going. Those errors pass: find a
    /// fresh host and try again. Real errors are thrown at once.
    @discardableResult
    private func call(_ method: String, _ params: OrderedJSON = .object([]), _ timeoutMS: Int = 20000,
                      attempts: Int = 5) throws -> Any? {
        try retry(method, attempts) { try callOnce(method, params, timeoutMS) }
    }

    private func retry<Value>(_ what: String, _ attempts: Int, _ run: () throws -> Value) throws -> Value {
        let attempts = max(1, attempts)
        for attempt in 0..<attempts {
            do {
                return try run()
            } catch let failure as BrowserError {
                if attempt + 1 >= attempts || !(failure.flapping || Browser.flapping(failure.message)) { throw failure }
                log?("extension host flapped on \(what), retrying")
                HostClient.sleep(1)
            }
        }
        throw BrowserError("extension host call \(what) failed")
    }

    private func callOnce(_ method: String, _ params: OrderedJSON, _ timeoutMS: Int) throws -> Any? {
        _ = try ensure()
        let said = try evaluate(HostClient.callCode(method, params, timeoutMS))
        guard let reply = said as? [String: Any] else {
            throw BrowserError("extension host call \(method) returned an unexpected reply")
        }
        guard JSON.truthy(reply["error"]) else {
            return reply["result"].flatMap { $0 is NSNull ? nil : $0 }
        }
        ready = false  // the host may have gone away; find it again on the next call
        backend = nil
        let (kind, flapping, claimedBySelf) = Browser.classifyHostError(reply["error"], sessionID: session?.session)
        throw BrowserError("\(method): \(kind)", kind: kind, flapping: flapping, claimedBySelf: claimedBySelf)
    }

    // MARK: sessions
    //
    // The extension books tab claims per session and turn and only `turnEnded`
    // releases them, so a claim that is never ended locks the user's tab out. Two
    // kinds of session are used here:
    //   * a temporary one per call, ended as soon as the call returns;
    //   * one "held" session, made by browser_claim_tab and ended by browser_release
    //     (or when this client closes).

    private func activate(_ ids: Session) throws {
        let live = try liveKernel()
        do {
            _ = try live.eval(HostClient.sessionCode(ids), timeout: 30, title: "browser session")
        } catch let failure as BrowserError {
            throw failure
        } catch {
            throw EngineError.runtime(Browser.kernelErrorMessage(error))
        }
        session = ids
    }

    private func freshSession() throws -> Session {
        let ids = Session(session: "cua-" + HostClient.identifier(), turn: "cua-" + HostClient.identifier())
        try activate(ids)
        return ids
    }

    func heldTabs() -> [Any] { (held?.tabs ?? []).sorted().map(\.json) }

    private func endSession(_ ids: Session) throws {
        do {
            try call("turnEnded", HostClient.sessionParams(ids), 20000)
        } catch let failure as BrowserError {
            log?("turnEnded failed: \(failure.message)")
        }
    }

    private func claim(_ tab: TabID) throws {
        do {
            try call("claimUserTab", HostClient.tabParams(tab), 20000)
        } catch let failure as BrowserError {
            guard failure.kind == "already claimed" else { throw failure }
            // Our own second try, landing after the claim had already gone through.
            if failure.claimedBySelf { return }
            throw BrowserError("The tab is still claimed by an earlier browser session (a leftover "
                + "from a crashed or interrupted run); reload the Codex/ChatGPT extension "
                + "in the browser, or use another tab.", kind: "already claimed")
        }
    }

    private func detach(_ tab: TabID) throws {
        do {
            try call("detach", HostClient.tabParams(tab), 20000)
        } catch let failure as BrowserError {
            log?("could not detach tab: \(failure.message)")
        }
    }

    /// CDP access to a claimed tab for as long as `body` runs. The tab is detached
    /// whichever way that ends; a failure to detach that is not the browser's takes
    /// the place of the first, as it does in the Python engine's `finally`.
    private func attached<Value>(_ tab: TabID, _ body: () throws -> Value) throws -> Value {
        let outcome: Result<Value, Error>
        do {
            try call("attach", HostClient.attachParams(tab), 20000)
            outcome = .success(try body())
        } catch {
            outcome = .failure(error)
        }
        try detach(tab)
        return try outcome.get()
    }

    /// (what `action` gave, whether the tab is held) on a claimed, attached tab.
    ///
    /// A tab held by browser_claim_tab stays claimed afterwards; anything else runs
    /// in a temporary session that is ended whichever way the action ends, so
    /// nothing is left claimed.
    private func inSession<Value>(_ named: Any?, _ action: (TabID) throws -> Value) throws -> (Value, Bool) {
        let tab = Browser.tabID(named)
        let keeping = held.flatMap { $0.tabs.contains(tab) ? $0.ids : nil }
        let temporary = keeping == nil ? try freshSession() : nil
        if let keeping { try activate(keeping) }
        let outcome: Result<Value, Error>
        do {
            if temporary != nil { try claim(tab) }
            outcome = .success(try attached(tab) { try action(tab) })
        } catch {
            outcome = .failure(error)
        }
        if let temporary {
            try endSession(temporary)
            session = nil
        }
        return (try outcome.get(), keeping != nil)
    }

    /// Evaluate a JSON.stringify(…) expression in the page: what it stands for, or
    /// nothing when the page gave no object.
    private func pageValue(_ tab: TabID, _ expression: String, _ timeoutMS: Int = 40000,
                           attempts: Int = 3) throws -> [String: Any] {
        let command = OrderedJSON.object([("expression", .string(expression)), ("returnByValue", .bool(true))])
        let result = try call("executeCdp", HostClient.cdpParams(tab, "Runtime.evaluate", command), timeoutMS,
                              attempts: attempts)
        let value = ((result as? [String: Any])?["result"] as? [String: Any])?["value"]
        return (value as? String).flatMap { Browser.parse($0) as? [String: Any] } ?? [:]
    }

    // MARK: what the tools call

    func info() throws -> [String: Any] {
        try retry("getInfo", 5) { try ensure() }
    }

    func tabs() throws -> [[String: Any]] {
        (try call("getUserTabs", .object([]), 20000) as? [Any] ?? []).compactMap { $0 as? [String: Any] }
    }

    /// This extension build has neither `executeTabRead` nor the
    /// `browser_user_get_tab_context` command, so the page is read the way a browser
    /// agent reads it: claim the tab into a session, attach, evaluate a small
    /// expression over CDP, then end the turn so that the claim is released.
    func tabContext(_ tab: Any?, expectedURL: Any?) throws -> [String: Any] {
        let (page, held) = try inSession(tab) { tab -> [String: Any] in
            let page = try pageValue(tab, HostClient.contextExpression())
            guard page["text"] is String else { throw BrowserError("the tab did not return readable text") }
            return page
        }
        let text = ((page["text"] as? String) ?? "").unicodeScalars
        return [
            "url": JSON.truthy(page["url"]) ? page["url"]! : expectedURL ?? NSNull(),
            "title": page["title"] ?? NSNull(),
            "text": String(String.UnicodeScalarView(text.prefix(Browser.textLimit))),
            "truncated": JSON.truthy(page["truncated"]) || text.count > Browser.textLimit,
            "held": held,
        ]
    }

    func claimTab(_ tab: Any?) throws -> [String: Any] {
        let tab = Browser.tabID(tab)
        if let held {
            try activate(held.ids)
        } else {
            held = (try freshSession(), [])
        }
        if held?.tabs.contains(tab) != true {
            try claim(tab)
            held?.tabs.insert(tab)
        }
        try attached(tab) {}  // proves the tab can be scripted (chrome:// pages cannot)
        return ["id": tab.json, "held": true, "heldTabs": heldTabs()]
    }

    func release() throws -> [Any] {
        guard let held else { return [] }
        let tabs = held.tabs.sorted()
        try activate(held.ids)
        for tab in tabs { try detach(tab) }
        try endSession(held.ids)
        self.held = nil
        session = nil
        return tabs.map(\.json)
    }

    func navigate(_ tab: Any?, _ url: Any?) throws -> [String: Any] {
        let target = PythonText.strip(JSON.truthy(url) ? PythonText.str(url) : "")
        guard !target.isEmpty else { throw BrowserError("url is required") }
        let (landed, held) = try inSession(tab) { tab -> [String: Any] in
            try call("executeCdp", HostClient.cdpParams(tab, "Page.navigate", .object([("url", .string(target))])),
                     40000)
            var page: [String: Any] = [:]
            let deadline = HostClient.clock() + 15
            while HostClient.clock() < deadline,
                  !(page["state"] as? String == "complete" && JSON.truthy(page["url"])) {
                HostClient.sleep(0.5)
                page = try pageValue(tab, HostClient.stateExpression, 20000)
            }
            return ["id": tab.json, "url": JSON.truthy(page["url"]) ? page["url"]! : target,
                    "title": page["title"] ?? NSNull(), "readyState": page["state"] ?? NSNull()]
        }
        return landed.merging(["held": held]) { _, held in held }
    }

    func click(_ tab: Any?, _ selector: Any?, host: String?) throws -> [String: Any] {
        let selector = PythonText.strip(JSON.truthy(selector) ? PythonText.str(selector) : "")
        guard !selector.isEmpty else { throw BrowserError("selector is required") }
        let expression = HostClient.clickExpression(selector, host: host)
        let (outcome, held) = try inSession(tab) { tab -> [String: Any] in
            // One attempt only: a lost response must not turn into a second click.
            try pageValue(tab, expression, attempts: 1).merging(["id": tab.json]) { _, id in id }
        }
        return outcome.merging(["held": held]) { _, held in held }
    }
}
