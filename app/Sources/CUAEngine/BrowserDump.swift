import Foundation

/// Answers kept in a list: one is handed out each time it is asked for, and the last
/// one again for as long as asked.
final class Listed {
    private var queues: [String: [Any]]

    init(_ queues: [String: [Any]]) { self.queues = queues }

    func next(_ name: String) -> Any? {
        var queue = queues[name] ?? []
        guard !queue.isEmpty else { return nil }
        let entry = queue.count > 1 ? queue.removeFirst() : queue[0]
        queues[name] = queue
        return entry
    }

    /// The lists in a JSON object: a value that is not a list is a list of one.
    static func queues(_ given: Any?) -> [String: [Any]] {
        (given as? [String: Any] ?? [:]).mapValues { $0 as? [Any] ?? [$0] }
    }
}

/// What stands where an extension host would, for a `HostClient` under test: every
/// kernel started answers from the same lists and notes what it was asked to run.
/// The seams it takes over are put back by `remove()`.
final class ListedHost {
    private let answers: Listed
    private let printed: Listed
    private var started = 0
    private var ids = 0
    private var time = 0.0
    private weak var current: Kernel?
    private(set) var evals: [[String: Any]] = []
    private(set) var slept: [Double] = []
    private(set) var closed: [Int] = []
    private(set) var stopped: [Int] = []
    var log: [String] = []
    private let before = (Browser.lsof, Browser.socketDirectory, HostClient.startKernel, HostClient.sleep,
                          HostClient.clock, HostClient.identifier)

    /// {"lsof": what `lsof` prints each time it is asked, "directory": the folder the
    /// sockets are in, "helpers" / "open": what installing the helpers and opening a
    /// host answer, "replies": {method: answers}}. An answer is the text the kernel
    /// writes, or a value written as JSON, or {"raise": text} for a kernel that fails.
    init(_ script: [String: Any]) {
        var queues = Listed.queues(script["replies"]).reduce(into: [String: [Any]]()) { $0["call " + $1.key] = $1.value }
        queues["helpers"] = script["helpers"] as? [Any] ?? ["helpers-ready"]
        queues["open"] = script["open"] as? [Any]
            ?? [["path": "listed", "info": ["type": "extension", "name": "Listed"]] as [String: Any]]
        answers = Listed(queues)
        printed = Listed(["lsof": script["lsof"] as? [Any] ?? [script["lsof"] as? String ?? ""]])
        Browser.lsof = { [printed] in printed.next("lsof") as? String }
        Browser.socketDirectory = DebugDump.folder(script["directory"])
        HostClient.startKernel = { [unowned self] _ in self.start() }
        HostClient.sleep = { [unowned self] seconds in
            self.slept.append(seconds)
            self.time += seconds
        }
        HostClient.clock = { [unowned self] in self.time }
        HostClient.identifier = { [unowned self] in
            self.ids += 1
            return String(self.ids)
        }
    }

    func remove() {
        (Browser.lsof, Browser.socketDirectory, HostClient.startKernel, HostClient.sleep, HostClient.clock,
         HostClient.identifier) = before
    }

    var kernels: Int { started }

    /// The kernel last started stops answering to `alive()`, as one that died would.
    func kill() { current?.dead = true }

    private func start() -> Kernel {
        started += 1
        let kernel = Kernel(started, self)
        current = kernel
        return kernel
    }

    final class Kernel: BrowserKernel {
        let number: Int
        private let host: ListedHost
        var dead = false

        init(_ number: Int, _ host: ListedHost) {
            self.number = number
            self.host = host
        }

        func alive() -> Bool { !dead }
        func close() { host.closed.append(number) }
        func stopNow() { host.stopped.append(number) }

        func eval(_ code: String, timeout: TimeInterval, title: String) throws -> String {
            let helpers = code == HostClient.helpers
            host.evals.append(["kernel": number, "code": helpers ? "<helpers>" : code, "timeout": timeout,
                               "title": title])
            let call = "__cuaHostCall(\""
            var answer: Any?
            if helpers {
                answer = host.answers.next("helpers")
            } else if title == "browser session" {
                answer = ""
            } else if code.contains("__cuaHostOpen(") {
                answer = host.answers.next("open")
            } else if let from = code.range(of: call), let to = code[from.upperBound...].firstIndex(of: "\"") {
                answer = host.answers.next("call " + code[from.upperBound..<to]) ?? (["result": NSNull()] as [String: Any])
            }
            if let failing = answer as? [String: Any], failing.count == 1, let why = failing["raise"] as? String {
                throw EngineError.runtime(why)
            }
            return (answer as? String) ?? JSON.dumps(answer)
        }
    }

    /// Run {"op": …} steps against a `HostClient` and say what each gave.
    func run(_ steps: [[String: Any]]) -> [Any] {
        let client = HostClient(log: { [unowned self] in self.log.append($0) })
        return steps.map { step -> [String: Any] in
            do {
                var value: Any?
                switch (step["op"] as? String) ?? "" {
                case "info": value = try client.info()
                case "tabs": value = try client.tabs()
                case "held_tabs": value = client.heldTabs()
                case "tab_context": value = try client.tabContext(step["tab"], expectedURL: step["url"])
                case "claim_tab": value = try client.claimTab(step["tab"])
                case "release": value = try client.release()
                case "navigate": value = try client.navigate(step["tab"], step["url"])
                case "click": value = try client.click(step["tab"], step["selector"], host: step["host"] as? String)
                case "close": client.close()
                case "abandon": client.abandon()
                case "kill": kill()
                default: return ["error": "no such step", "browser": false]
                }
                return ["value": value ?? NSNull()]
            } catch let failure as BrowserError {
                return ["error": failure.message, "browser": true]
            } catch {
                return ["error": (error as? EngineError)?.message ?? error.localizedDescription, "browser": false]
            }
        }
    }

    /// What a test compares: the steps' results and everything the client did to get them.
    func report(_ results: [Any]) -> [String: Any] {
        ["results": results, "evals": evals, "slept": slept, "log": log, "kernels": kernels, "closed": closed,
         "stopped": stopped]
    }
}

/// A browser that answers the tools from a list, and notes what they asked of it.
/// Where the list has nothing for a call, the call simply goes well.
final class ListedBrowser: BrowserClient {
    private let answers: Listed
    private var held: [Any] = []
    private(set) var calls: [[String: Any]] = []

    /// {"tabs": […], "info": […], "tab_context": […], …}: the answers of each call. An
    /// answer of {"error": text} is a refusal by the browser side, {"fails": text}
    /// a kernel that failed.
    init(_ script: [String: Any]) { answers = Listed(Listed.queues(script)) }

    private func holds(_ tab: Any?) -> Bool {
        held.contains { JSON.dumps($0) == JSON.dumps(tab) }
    }

    private func sorted() -> [Any] {
        held.sorted { one, other in
            if case .int(let first) = JSON.kind(one), case .int(let second) = JSON.kind(other) { return first < second }
            return PosixPath.precedes(JSON.dumps(one), JSON.dumps(other))
        }
    }

    private func answer(_ name: String, _ arguments: [Any?], otherwise: () -> Any) throws -> Any {
        calls.append(["op": name, "args": arguments.map { $0 ?? NSNull() }])
        guard let entry = answers.next(name) else { return otherwise() }
        if let refusal = entry as? [String: Any], refusal.count == 1 {
            if let why = refusal["error"] as? String { throw BrowserError(why) }
            if let why = refusal["fails"] as? String { throw EngineError.runtime(why) }
        }
        return entry
    }

    func info() throws -> [String: Any] {
        try answer("info", []) { ["type": "extension", "name": "Listed"] } as? [String: Any] ?? [:]
    }

    func heldTabs() -> [Any] { sorted() }

    func tabs() throws -> [[String: Any]] {
        (try answer("tabs", []) { [Any]() } as? [Any] ?? []).compactMap { $0 as? [String: Any] }
    }

    func tabContext(_ tab: Any?, expectedURL: Any?) throws -> [String: Any] {
        try answer("tab_context", [tab, expectedURL]) {
            ["url": expectedURL ?? NSNull(), "title": "Title", "text": "Text", "truncated": false,
             "held": holds(tab)] as [String: Any]
        } as? [String: Any] ?? [:]
    }

    func claimTab(_ tab: Any?) throws -> [String: Any] {
        try answer("claim_tab", [tab]) {
            if !holds(tab) { held.append(tab ?? NSNull()) }
            return ["id": tab ?? NSNull(), "held": true, "heldTabs": sorted()] as [String: Any]
        } as? [String: Any] ?? [:]
    }

    func release() throws -> [Any] {
        let released = try answer("release", []) { sorted() } as? [Any] ?? []
        held = []
        return released
    }

    func navigate(_ tab: Any?, _ url: Any?) throws -> [String: Any] {
        try answer("navigate", [tab, url]) {
            ["id": tab ?? NSNull(), "url": url ?? NSNull(), "title": "Landed", "readyState": "complete",
             "held": holds(tab)] as [String: Any]
        } as? [String: Any] ?? [:]
    }

    func click(_ tab: Any?, _ selector: Any?, host: String?) throws -> [String: Any] {
        try answer("click", [tab, selector, host]) {
            ["found": true, "tag": "A", "text": "", "id": tab ?? NSNull(), "held": holds(tab)] as [String: Any]
        } as? [String: Any] ?? [:]
    }

    func close() {
        calls.append(["op": "close", "args": sorted()])
        held = []
    }

    func abandon() {
        calls.append(["op": "abandon", "args": sorted()])
        held = []
    }
}

/// What a test holds against the Python engine's browser code. As with the other
/// dumps, none of these can approve anything, and none reaches a browser: the hosts
/// are a text the caller gives in place of `lsof`'s, the kernel and the browser
/// answer from lists, and a question to the user has no dialog to be asked in.
extension DebugDump {
    static func browser(_ name: String) throws -> Int32 {
        switch name {
        case "browser-helpers":
            Terminal.write(HostClient.helpers)
        case "url-hosts":
            // [url, …]: the host each is judged by.
            let urls = JSON.parse(Terminal.input()) as? [Any] ?? []
            Terminal.out(JSON.dumps(urls.map { Authorization.urlHost($0) }, indent: 2))
        case "host-patterns":
            // [entry, …]: the pattern each reduces to ("" when blank), or null when refused.
            let entries = JSON.parse(Terminal.input()) as? [Any] ?? []
            Terminal.out(JSON.dumps(entries.map { Policy.hostPattern($0) ?? NSNull() as Any }, indent: 2))
        case "browser-policy":
            // {"policy", "cases": [{"level", "url"}], "tabs"}: what each case is decided
            // as, without asking and with it, and which of the tabs may be listed.
            noDialog()
            let asked = JSON.object(Terminal.input()) ?? [:]
            var policy = try Policy.from(asked["policy"])
            let cases = (asked["cases"] as? [[String: Any]] ?? []).map { asking -> [String: Any] in
                let level = (asking["level"] as? String) ?? "read", url = asking["url"]
                let host = Authorization.urlHost(url)
                var decided: [String: Any] = [
                    "host": host, "allowed": Authorization.browserAllowed(policy, level, host) ?? NSNull() as Any,
                ]
                do {
                    decided["outcome"] = ["host": try Authorization.authorizeBrowser(&policy, level, url)]
                } catch EngineError.denied(let why) {
                    decided["outcome"] = ["denied": why]
                } catch {
                    decided["outcome"] = ["failed": "\(error)"]
                }
                return decided
            }
            let (shown, hidden) = Authorization.readableTabs(policy, asked["tabs"] as? [[String: Any]] ?? [])
            Terminal.out(JSON.dumps(["enabled": Authorization.browserEnabled(policy), "cases": cases,
                                     "shown": shown, "hidden": hidden], indent: 2))
        case "browser-discovery":
            // {"lsof": what lsof printed, "directory": the folder the sockets are in}: the
            // plugin under $HOME, and the hosts that text says are running.
            let asked = JSON.object(Terminal.input()) ?? [:]
            let printed = (asked["lsof"] as? String) ?? ""
            Browser.lsof = { printed }
            Browser.socketDirectory = folder(asked["directory"])
            let plugin = Browser.pluginPaths()
            Terminal.out(JSON.dumps([
                "plugin": plugin.map { ["source": $0.source, "version": $0.version, "host": $0.host] } ?? NSNull() as Any,
                "holders": Browser.socketHolders(Browser.socketDirectory)
                    .mapValues { [$0.command ?? NSNull() as Any, $0.pid ?? NSNull() as Any] },
                "sockets": Browser.hostSockets(),
                "browsers": Browser.connectedBrowsers().map { $0 ?? NSNull() as Any },
                "report": Browser.report(),
            ], indent: 2))
        case "browser-client":
            // What `ListedHost` takes, and "steps": the client's calls, run against a
            // kernel that answers from those lists.
            let asked = JSON.object(Terminal.input()) ?? [:]
            let host = ListedHost(asked)
            Terminal.out(JSON.dumps(host.report(host.run(asked["steps"] as? [[String: Any]] ?? [])), indent: 2))
        default:
            Terminal.err("error: nothing to dump under '\(name)'")
            return 2
        }
        return 0
    }

    /// The folder a dump looks for sockets in: the one it is given, and never the one
    /// real hosts are in, by whatever name it is asked for.
    static func folder(_ given: Any?) -> String {
        let nowhere = "/nonexistent/codex-browser-use", real = "/tmp/codex-browser-use"
        guard let folder = given as? String, !folder.isEmpty else { return nowhere }
        var asked = stat(), kept = stat()
        if stat(folder, &asked) == 0, stat(real, &kept) == 0, asked.st_dev == kept.st_dev, asked.st_ino == kept.st_ino {
            return nowhere
        }
        return PosixPath.real(folder).lowercased() == PosixPath.real(real).lowercased() ? nowhere : folder
    }

    /// The browser the tools get in `calls`: one that answers from asked["browser"].
    /// The hosts browser_status lists are the ones asked["lsof"] and asked["sockets"]
    /// describe, and no kernel can be started, whatever is asked.
    static func listedBrowser(_ asked: [String: Any], for service: Service) -> ListedBrowser {
        let printed = (asked["lsof"] as? String) ?? ""
        Browser.lsof = { printed }
        Browser.socketDirectory = folder(asked["sockets"])
        HostClient.startKernel = { _ in throw EngineError.runtime("no kernel is started from here") }
        let browser = ListedBrowser(asked["browser"] as? [String: Any] ?? [:])
        service.browser = browser
        return browser
    }
}
