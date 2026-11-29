import Foundation

/// Changes whenever a file does: its modification time and size, or nil while there
/// is none.
struct FileStamp: Equatable {
    let seconds: Int
    let nanoseconds: Int
    let size: Int64

    init?(_ path: String) {
        var info = stat()
        guard stat(path, &info) == 0 else { return nil }
        seconds = info.st_mtimespec.tv_sec
        nanoseconds = info.st_mtimespec.tv_nsec
        size = info.st_size
    }
}

/// One connection to the Computer Use service and the tools that go through it:
/// what an MCP session, a one-off command and the resident process all run. The
/// browser tools go another way, through a client of their own (`browser`).
public final class Service {
    public typealias Log = (String) -> Void

    /// What the service is asked, by the names it knows the requests under.
    enum Request {
        static let listApps = "ComputerUseIPCListAppsRequest"
        static let getSkyshot = "ComputerUseIPCAppGetSkyshotRequest"
        static let performAction = "ComputerUseIPCAppPerformActionRequest"
        static let frontmostWindow = "ComputerUseIPCFrontmostWindowRequest"
    }

    public internal(set) var policy: Policy
    /// Whose call is being served, which says whose host apps are off limits.
    enum Caller {
        /// Whoever started this process.
        case thisProcess
        /// Somebody else, who runs in these apps (in none of this Mac's, for an HTTP peer).
        case hosted([HostApp])
        /// Nobody: a daemon between two requests. Nothing is driven.
        case nobody
    }
    var caller: Caller
    private var ownHosts: [HostApp]?
    /// The apps that host whoever makes the call being served; for this process's
    /// own caller they are worked out once. nil when they cannot be told (nothing is
    /// driven then): a chain that could not be followed is looked at again next time.
    public var hosts: [HostApp]? {
        switch caller {
        case .hosted(let apps): return apps
        case .nobody: return nil
        case .thisProcess:
            if ownHosts == nil { ownHosts = Hosts.ancestors(of: getpid()) }
            return ownHosts
        }
    }
    let log: Log?
    /// One tool call per process (the command line): nothing may be held across calls.
    let oneShot: Bool
    private var screenshots: String?
    // A server that lasts as long as an MCP session follows edits to the policy and
    // approvals files; this is what they looked like when last read.
    private var policyStamp: FileStamp?
    private var approvalsStamp: FileStamp?
    var policyError: String?
    /// Apps whose window last showed a site on the browser deny list: bundle → hosts.
    var shownDenied: [String: [String]] = [:]
    private let lock = NSLock()
    private var repl: NodeRepl?
    /// (request type, payload, seconds to wait) → the service's reply.
    typealias Transport = (String, [String: Any], TimeInterval) throws -> [String: Any]
    /// Stands in for the way to the service when set. Only tests set it: they record
    /// what would have been sent, and nothing reaches a real app.
    var transport: Transport?
    /// The way to the browser, made when a browser tool first needs it. A test puts
    /// its own here, so that the tools reach no real browser.
    var browser: BrowserClient?

    public init(screenshots: String? = nil, log: Log? = nil, oneShot: Bool = false,
                hosts: [HostApp]? = nil) throws {
        var policy = try Policy.load()
        let wanted = screenshots.flatMap { $0.isEmpty ? nil : $0 }
        if let wanted { policy.screenshots = wanted }
        self.policy = policy
        self.screenshots = wanted
        self.log = log
        self.oneShot = oneShot
        self.caller = hosts.map(Caller.hosted) ?? .thisProcess
        policyStamp = FileStamp(Config.policyPath())
        approvalsStamp = FileStamp(Config.approvalsPath())
    }

    /// Start over from the policy file, as every one-off call does. Approvals held in
    /// memory go with the old policy: what the next call may do is what a new process
    /// would be allowed (the file, and approvals.json). A broken file throws, as at
    /// startup.
    public func refreshPolicy(screenshots: String? = nil) throws {
        var fresh = try Policy.load()
        if let screenshots, !screenshots.isEmpty { fresh.screenshots = screenshots }
        policy = fresh
        shownDenied = [:]
    }

    /// Take over what was edited since the last call. A changed policy file replaces
    /// the policy; one that cannot be used stops every tool until it is fixed, as it
    /// would stop a start. Approvals withdrawn from approvals.json are withdrawn here
    /// too, so revoking one reaches a running session.
    func followPolicyFiles() {
        let stamp = FileStamp(Config.policyPath())
        if stamp != policyStamp {
            policyStamp = stamp
            do {
                var fresh = try Policy.load()
                fresh.sessionApprovals = policy.sessionApprovals
                if let screenshots { fresh.screenshots = screenshots }
                policy = fresh
                policyError = nil
                log?("the policy file changed: read again (mode: \(fresh.mode))")
                Audit.write(fresh, ["event": "policy_reloaded", "mode": fresh.mode])
            } catch {
                policyError = message(of: error)
                log?("the policy file changed and cannot be used: \(message(of: error))")
            }
        }
        let approvals = FileStamp(Config.approvalsPath())
        if approvals != approvalsStamp {
            approvalsStamp = approvals
            if !policy.sessionApprovals.isEmpty, policy.approvalsPersist {
                let stored = Approvals.load()
                policy.sessionApprovals = policy.sessionApprovals.filter { Approvals.active(stored[$0.key]) }
            }
        }
    }

    // MARK: the bridge

    /// Bring up the service and the node_repl bridge when they are not up yet.
    ///
    /// `ping` succeeds even when the service cannot start its own app-server, so a
    /// listening socket does not prove a working service. It is therefore probed
    /// with a real request and, when that fails, restarted with a `codex` on its
    /// PATH, which is what takes the Codex desktop app off the list of requirements.
    func bridge() throws -> NodeRepl {
        lock.lock()
        defer { lock.unlock() }
        if let held = repl {
            if held.alive() { return held }
            held.close()
            repl = nil
        }
        let (ok, detail) = Guard.ensureSocket(log)
        guard ok else { throw EngineError.runtime(detail) }
        log?(detail)
        let started = try NodeRepl(log: log).start()
        repl = started
        if !healthy(started) { return try heal() }
        return started
    }

    /// True when the service can reach its app-server.
    private func healthy(_ repl: NodeRepl) -> Bool {
        do {
            let reply = try repl.request(Request.listApps, [:], timeout: 60)
            if JSON.truthy(reply["ok"]) { return true }
            log?("service health probe failed: \((reply["error"] as? String) ?? "no reason given")")
        } catch {
            log?("health probe raised: \(message(of: error))")
        }
        return false
    }

    /// Restart the service with a codex on its PATH and build the bridge again.
    private func heal() throws -> NodeRepl {
        if Guard.codexAppRunning() {
            throw EngineError.runtime("Computer Use service cannot reach its app-server, and the Codex "
                + "desktop app owns the running instance.\n"
                + "  Restart Codex, or quit it so this server can manage the service.")
        }
        log?("restarting Computer Use service")
        let (ok, detail) = Guard.restartService(log)
        guard ok else { throw EngineError.runtime("Computer Use service restart failed: \(detail)") }
        repl?.close()
        repl = nil
        let started = try NodeRepl(log: log).start()
        repl = started
        guard healthy(started) else {
            throw EngineError.runtime("Computer Use service still cannot reach its app-server after a "
                + "restart. See \(Config.join(Config.stateDir(), "service.log")) for the service's own output.")
        }
        log?("service recovered: \(detail)")
        return started
    }

    func resetBridge() {
        lock.lock()
        defer { lock.unlock() }
        repl?.close()
        repl = nil
    }

    /// Leave nothing behind: release held browser tabs, stop the kernels.
    public func shutdown() {
        closeBrowser()
        resetBridge()
    }

    /// For when a signal ends the process: stop the kernel without taking the lock,
    /// which the interrupted call may be holding.
    public func abandon() {
        browser?.abandon()
        repl?.stopNow()
    }

    /// One service request and its reply, building the bridge again once when the
    /// transport is lost.
    ///
    /// A session can outlive the service (its LaunchAgent removed, a crash): the
    /// kernel is still up, the socket is not. Every request comes through here, the
    /// one that asks about the app included, since that is the first one of any app
    /// tool and so the one that finds out.
    func request(_ type: String, _ payload: [String: Any], timeout: TimeInterval = 120) throws -> [String: Any] {
        func send() throws -> [String: Any] {
            try transport?(type, payload, timeout) ?? bridge().request(type, payload, timeout: timeout)
        }
        let reply = try send()
        guard !JSON.truthy(reply["ok"]), reply["kind"] as? String == "transport" else { return reply }
        log?("transport failure, restarting bridge: \((reply["error"] as? String) ?? "")")
        resetBridge()
        return try send()
    }

    /// The result of a service request, or the error with what went wrong.
    func call(_ type: String, _ payload: [String: Any], timeout: TimeInterval = 120) throws -> Any? {
        let reply = try request(type, payload, timeout: timeout)
        if JSON.truthy(reply["ok"]) { return reply["result"] }
        throw EngineError.runtime((reply["error"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? JSON.dumps(reply))
    }

    // MARK: policy

    func authorisedApp(_ named: Any?) throws -> (String, Target) {
        guard let app = (named as? String)?.trimmingCharacters(in: .whitespacesAndNewlines), !app.isEmpty else {
            throw EngineError.runtime("app is required")
        }
        let target = try Authorization.resolveTarget(app) { type, payload, timeout in
            try self.request(type, payload, timeout: timeout)
        }
        let grant = try Authorization.authorize(&policy, target, app, hosts: hosts)
        Audit.write(policy, [
            "event": "app_authorised",
            "app": target.bundleID,
            "display_name": target.displayName,
            "risk": target.risk ?? NSNull(),
        ])
        return (grant, target)
    }

    // MARK: tool calls

    /// `tools/call` as MCP sends it: {"name", "arguments"}.
    public func handle(_ params: [String: Any]) -> [String: Any] {
        let arguments = JSON.truthy(params["arguments"]) ? params["arguments"] : [String: Any]()
        guard let arguments = arguments as? [String: Any] else { return failure("arguments must be an object") }
        return handleToolCall((params["name"] as? String) ?? "", arguments)
    }

    /// One tool call, answered the way MCP answers: content blocks, and `isError`
    /// when it was refused or failed. A refusal is also written to the audit log.
    public func handleToolCall(_ name: String, _ arguments: [String: Any]) -> [String: Any] {
        if !oneShot { followPolicyFiles() }
        // browser_release is let through: a broken policy must not strand a claimed tab.
        if let policyError, name != "computer_use_status", name != "browser_release" {
            return failure("\(policyError)\nNothing runs until the policy file is fixed.")
        }
        do {
            if name == "computer_use_status" { return text(JSON.dumps(status(), indent: 2, ensureASCII: true)) }
            guard let tool = Service.handlers[name] else { return failure("unknown tool: \(name)") }
            return try tool(self)(arguments)
        } catch {
            let why = message(of: error)
            Audit.write(policy, ["event": "refused", "tool": name, "app": arguments["app"] ?? NSNull(), "reason": why])
            var shown = error is EngineError ? why : "Computer Use failed: \(why)"
            // The way out, when it is known, for what failed in or on the way to the
            // service. A refusal gets none: it is not something to get around. The
            // browser tools say their own. The audit line keeps the bare reason.
            if case EngineError.runtime = error,
               !PythonText.hasPrefix(name, "browser_"),
               let hint = Hints.text(for: why, app: arguments["app"]) {
                shown += "\n" + hint
            }
            return failure(shown)
        }
    }

    func listApps(_ arguments: [String: Any]) throws -> [String: Any] {
        let found = try call(Request.listApps, [:], timeout: 90) as? [Any] ?? []
        let apps: [[String: Any]] = found.compactMap { $0 as? [String: Any] }.map { item in
            let named = JSON.truthy(item["bundleIdentifier"]) ? item["bundleIdentifier"] : item["displayName"]
            var app: [String: Any] = ["id": JSON.truthy(named) ? named! : "unknown"]
            for key in ["displayName", "appPath", "isRunning", "isFrontmost", "lastUsedDate", "useCount"] {
                app[key] = item[key] ?? NSNull()
            }
            return app
        }
        return json(apps)
    }

    func getAppState(_ arguments: [String: Any]) throws -> [String: Any] {
        let (query, limit) = try StateText.parseNarrowing(arguments)
        let (app, target) = try authorisedApp(arguments["app"])
        var payload: [String: Any] = ["app": app]
        if query != nil || limit != nil {
            payload["disableDiff"] = true
        } else if let diff = arguments["disable_diff"], !(diff is NSNull) {
            payload["disableDiff"] = JSON.truthy(diff)
        }
        return try renderState(target, try call(Request.getSkyshot, payload, timeout: 180),
                               query: query, limit: limit)
    }

    func renderState(_ target: Target, _ result: Any?, query: String? = nil, limit: Int? = nil) throws -> [String: Any] {
        guard let result = result as? [String: Any] else {
            throw EngineError.runtime("service returned no app state")
        }
        guard let skyshot = result["skyshot"] as? [String: Any] else {
            throw EngineError.runtime("service returned no skyshot for \(target.bundleID)")
        }
        try refuseDeniedSites(target, skyshot)
        guard var text = (skyshot["text"] as? String).map(StateText.oneLinePerNode) else {
            throw EngineError.runtime("service returned no accessibility text")
        }
        text = StateText.narrowed(text, query: query, limit: limit)
        if let instructions = skyshot["appSpecificInstructions"] as? String,
           !instructions.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            text = "<app_specific_instructions>\n\(instructions)\n</app_specific_instructions>\n\(text)"
        }
        var blocks: [[String: Any]] = [["type": "text", "text": text]]
        let mode = Authorization.screenshotMode(policy, target)
        if let url = (skyshot["screenshot"] as? [String: Any])?["url"] as? String, !url.isEmpty {
            if mode == "image" || mode == "both" {
                do {
                    let (data, mime) = try Screenshots.read(url)
                    blocks.append(["type": "image", "data": data, "mimeType": mime])
                } catch {
                    log?("screenshot unavailable: \(message(of: error))")
                    blocks.append(["type": "text", "text": "[screenshot unavailable: \(message(of: error))]"])
                }
            } else if mode == "text" {
                blocks.append(["type": "text", "text": "[screenshot: \(url)]"])
            }
        }
        return ["content": blocks]
    }

    /// A browser driven as an app is still bound by the browser deny list. With every
    /// state of a browser the service names the hosts of the page in the front tab,
    /// frames included. If one is on the deny list the state is withheld, tree and
    /// screenshot alike, and the app is not acted on again until a later look finds
    /// another page there. A one-off call cannot remember that, so from the command
    /// line only the reading is refused.
    private func refuseDeniedSites(_ target: Target, _ skyshot: [String: Any]) throws {
        let hosts = Authorization.deniedHosts(policy, skyshot["observedHostnames"])
        guard !hosts.isEmpty else {
            shownDenied[target.bundleID] = nil
            return
        }
        shownDenied[target.bundleID] = hosts
        throw EngineError.denied("\(target.displayName) is showing \(hosts.joined(separator: ", ")), which is "
            + "on the browser deny list (\(Config.policyPath())), so its window is not read. Ask the user to "
            + "move to another page, then call get_app_state again.")
    }

    func text(_ text: String) -> [String: Any] { ["content": [["type": "text", "text": text]]] }

    func json(_ value: Any) -> [String: Any] { text(JSON.dumps(value, indent: 2)) }

    func failure(_ message: String) -> [String: Any] {
        ["content": [["type": "text", "text": message]], "isError": true]
    }

    func message(of error: Error) -> String {
        (error as? EngineError)?.message ?? error.localizedDescription
    }

    // MARK: status

    /// Connect through the bridge and say whether the service answers.
    public func probe() -> [String: Any] {
        do {
            let repl = try bridge()
            return ["bridge": "running", "bridgeState": try repl.ping(), "appServerReachable": healthy(repl)]
        } catch {
            return ["bridge": "unavailable: \(message(of: error))"]
        }
    }

    /// The probe comes first: bringing the service up is the point of asking, and
    /// the rest then shows how things stand once it is up.
    public func status() -> [String: Any] {
        let probed = probe()
        var info = Service.environmentReport(policy)
        if let policyError { info["policyError"] = policyError }
        return info.merging(probed) { _, probed in probed }
    }

    /// The static half of the status, which `--manage status` reports on its own:
    /// components, backend, policy. It reads and starts nothing.
    static func environmentReport(_ policy: Policy) -> [String: Any] {
        let vendor = Config.vendorDir()
        var info: [String: Any] = [
            "version": Config.version,
            "engine": "native",
            "socket": Config.socketPath(),
            "socketConnectable": Guard.socketConnectable(),
            "servicePids": Guard.servicePids().map { Int($0) },
            "codexApp": Config.codexApp() ?? "(not found)",
            "codexAppRunning": Guard.codexAppRunning(),
            "cuaServiceApp": Config.cuaServiceApp(),
            "vendorDir": vendor ?? "(none)",
            "vendorCandidates": Config.vendorReport().filter { JSON.truthy($0["usable"]) }.compactMap { $0["path"] },
            "vendorHome": Config.vendorHomeTree,
            "launchAgent": Guard.agentInstalled() ? Guard.agentPlistPath() : "(not installed)",
            "launchAgentLoaded": Guard.agentLoaded(),
            "nodeRepl": Config.nodeReplCommand().0 ?? NSNull(),
            "cliDaemon": Daemon.report(),
            "approvalDialog": Dialog.consoleHelper() ?? "osascript",
            "policyMode": policy.mode,
            "policyPath": Config.policyPath(),
            "screenshots": policy.screenshots,
            "temporaryApprovalMinutes": policy.temporaryMinutes,
            "approvalPending": ApprovalLock.pending(),
        ]
        info.merge(Browser.report()) { _, browser in browser }
        if vendor == nil { info["vendorHint"] = Guard.noRuntimeHint() }
        return info
    }
}
