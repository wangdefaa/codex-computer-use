import Foundation

/// What is written for whoever started the program.
enum Terminal {
    /// False when there is no one left to read it.
    @discardableResult
    static func write(_ text: String, to handle: FileHandle = .standardOutput) -> Bool {
        (try? handle.write(contentsOf: Data(text.utf8))) != nil
    }

    static func out(_ text: String) { write(text + "\n") }
    static func err(_ text: String) { write(text + "\n", to: .standardError) }
    static func log(_ text: String) { err("[codex-computer-use] " + text) }

    static func input() -> String {
        String(decoding: FileHandle.standardInput.readDataToEndOfFile(), as: UTF8.self)
    }
}

/// SIGTERM and SIGINT: hosts stop a program with the first, Ctrl-C sends the second.
enum Signals {
    private static var sources: [DispatchSourceSignal] = []

    /// Run `handler` when either arrives, in place of dying of it.
    static func watch(_ handler: @escaping (Int32) -> Void) {
        for number in [SIGTERM, SIGINT] {
            signal(number, SIG_IGN)
            let source = DispatchSource.makeSignalSource(signal: number, queue: .global())
            source.setEventHandler { handler(number) }
            source.resume()
            sources.append(source)
        }
    }

    /// Run `cleanup`, then leave with the status a shell expects. A second signal
    /// during the cleanup ends the process outright.
    static func onTermination(_ cleanup: @escaping () -> Void) {
        watch { number in
            signal(number, SIG_DFL)
            cleanup()
            _exit(128 + number)
        }
    }
}

/// The `cua` program: the engine as an MCP server and as a command, and the
/// `codex app-server` stand-in the service finds on its PATH.
public enum CommandLineTool {
    static let usage = """
        usage: cua [--screenshots image|text|both|off] [COMMAND]

        With no command it is an MCP server on stdin and stdout.

          --preflight           check every prerequisite, the signed connection included, and exit
          --status              print how the service, the bridge and the policy stand, as JSON
          --install-agent       install or refresh the LaunchAgent that runs the service
          --remove-agent        remove the LaunchAgent from this user
          --fetch-vendor [VERSION]
                                download the runtime from OpenAI's distribution feed (default: the
                                build this project has verified; 'latest', or a version, to override)
          --install-vendor [DIR]
                                copy the runtime (service + node_repl + node) into DIR
                                (default ~/.codex-computer-use/vendor/macos)
          --restore-vendor [DIR]
                                swap the runtime in DIR with the one the last --fetch-vendor /
                                --install-vendor replaced (kept as DIR.previous)
          --vendor-list         list the builds OpenAI's distribution feed offers
          --dry-run             with --fetch-vendor: print the plan, download nothing
          --force               with --install-vendor / --fetch-vendor: replace an existing copy
          --vendor              show where the runtime is looked for and what is there
          --list-tools          print the tool catalogue as JSON
          --call TOOL           run one tool and print its result as JSON
          --json ARGS           the tool's arguments as a JSON object ('-' or absent: stdin)
          --daemon              serve --call requests from one resident process until idle;
                                --call starts it by itself (CUA_DAEMON_IDLE=0 turns it off)
          --stop-daemon         stop that resident process
          --http [--port N] [--bind A]
                                serve MCP over HTTP on A:N until SIGTERM / SIGINT (N: CUA_HTTP_PORT
                                or 47318; A: an IPv4 address of this Mac, CUA_HTTP_BIND or
                                127.0.0.1; 0.0.0.0 is every address, reachable from the network)
          --install-http [--port N] [--bind A]
                                install and load the LaunchAgent com.codex-computer-use.http;
                                without --port / --bind an installed one keeps its own
          --remove-http         unload com.codex-computer-use.http and delete its plist and token
          --http-status         print how the HTTP LaunchAgent and token stand, as JSON
          --set-http-token      replace the HTTP token with one of your own, read from stdin
                                (typed unseen at a terminal): 16 to 256 letters, digits and
                                - . _ ~ + /; a running listener is started again
          --new-http-token      replace the HTTP token with a new random one
          --manage OP           the console app's interface to the policy, approvals and state
                                files, as JSON: paths | status | policy-get | policy-set |
                                approvals | approval-revoke | vendor | vendor-feed. policy-set
                                and approval-revoke read a JSON object from stdin and check it
                                before anything is written
          --version             print the version
          --selftest            check the engine's own logic; needs no service
          --debug-dump NAME     print what a test compares with the Python engine
        """

    static let commands = ["--preflight", "--status", "--install-agent", "--list-tools", "--daemon",
                           "--stop-daemon", "--version", "--selftest", "--help", "--remove-agent"]

    static let httpFlags: Set<String> = ["--http", "--install-http", "--remove-http", "--http-status",
                                         "--set-http-token", "--new-http-token"]

    struct Options {
        var screenshots: String?
        var port: String?
        var bind: String?
        var call: String?
        var json: String?
        var debugDump: String?
        var fetchVendor: String?, installVendor: String?, restoreVendor: String?
        var flags: Set<String> = []
        var manage: String?
    }

    public static func run(_ arguments: [String]) -> Int32 {
        Guard.standIn = [Config.entry]
        // Writing to someone who has gone must fail, not kill.
        signal(SIGPIPE, SIG_IGN)
        if arguments.first == "app-server" { return AppServerShim.run(arguments) }
        var options = Options()
        if let problem = parse(arguments, into: &options) {
            Terminal.err("error: \(problem)")
            return 2
        }
        let has = options.flags.contains
        do {
            if has("--help") { Terminal.out(usage); return 0 }
            if has("--version") { Terminal.out(Config.version); return 0 }
            if has("--selftest") { return SelfTest.run() }
            if let name = options.debugDump { return try DebugDump.run(name) }
            // The same order as the Python engine's: the first one that is set wins.
            if let operation = options.manage { return manage(operation) }
            if has("--remove-agent") { return removeAgent() }
            if has("--remove-http") { return removeHTTP() }
            if let code = try runtimeCommand(options) { return code }
            if has("--install-agent") {
                let (ok, detail) = Guard.installAgent(Terminal.log)
                Terminal.out(detail)
                return ok ? 0 : 1
            }
            if has("--install-http") { return installHTTP(options) }
            if has("--new-http-token") { return replaceHTTPToken(custom: false) }
            if has("--set-http-token") { return replaceHTTPToken(custom: true) }
            if has("--http-status") {
                Terminal.out(JSON.dumps(HTTP.status(), indent: 2))
                return 0
            }
            if has("--list-tools") { return listTools() }
            if has("--stop-daemon") {
                Terminal.out(Daemon.stop() ? "daemon stopped" : "no daemon is running")
                return 0
            }
            if has("--daemon") { return try daemon() }
            if has("--http") { return try serveHTTP(options) }
            if let tool = options.call { return try call(tool, options) }
            if has("--preflight") { return try preflight(options) }
            if has("--status") { return try status(options) }
            return try serve(options)
        } catch let error as EngineError {
            Terminal.err(error.message)
            return 1
        } catch {
            Terminal.err("codex-computer-use: \(error.localizedDescription)")
            return 1
        }
    }

    /// nil, or what is wrong with the invocation.
    static func parse(_ arguments: [String], into options: inout Options) -> String? {
        var rest = arguments[...]
        while let argument = rest.popFirst() {
            var flag = argument, attached: String?
            if argument.hasPrefix("--"), let equals = argument.firstIndex(of: "=") {
                flag = String(argument[..<equals])
                attached = String(argument[argument.index(after: equals)...])
            }
            func value() -> String? { attached ?? rest.popFirst() }
            switch flag {
            case "--screenshots":
                guard let mode = value(), ["image", "text", "both", "off"].contains(mode) else {
                    return "--screenshots takes image, text, both or off"
                }
                options.screenshots = mode
            case "--port":
                guard let port = value() else { return "--port takes a port number in 1024...65535" }
                if HTTP.parsePort(port) == nil { return "--port must be a number in 1024...65535" }
                options.port = port
            case "--bind":
                let problem = "--bind must be an IPv4 address of this Mac, such as 127.0.0.1, or 0.0.0.0 for all of them"
                guard let bind = value() else { return problem }
                if HTTP.parseBind(bind) == nil { return problem }
                options.bind = bind
            case "--call":
                guard let tool = value() else { return "--call takes the name of a tool" }
                options.call = tool
            case "--json":
                guard let text = value() else { return "--json takes a JSON object" }
                options.json = text
            case "--debug-dump":
                guard let name = value() else { return "--debug-dump takes a name" }
                options.debugDump = name
            case "--manage":
                let operation = value()
                if let problem = manageProblem(operation) { return problem }
                options.manage = operation
            case "-h":
                options.flags.insert("--help")
            default:
                if httpFlags.contains(flag) {
                    if attached != nil { return "\(flag) takes no value" }
                    options.flags.insert(flag)
                    continue
                }
                if commands.contains(flag) { options.flags.insert(flag); continue }
                if runtimeFlags.contains(flag) {
                    if let problem = takeRuntimeFlag(flag, attached, &rest, into: &options) { return problem }
                    continue
                }
                return "unrecognized argument: \(argument)"
            }
        }
        if options.port != nil, !options.flags.contains("--help"),
           !options.flags.contains("--http"), !options.flags.contains("--install-http") {
            return "--port is only used with --http or --install-http"
        }
        if options.bind != nil, !options.flags.contains("--help"),
           !options.flags.contains("--http"), !options.flags.contains("--install-http") {
            return "--bind is only used with --http or --install-http"
        }
        return nil
    }

    // MARK: the MCP server

    static func serve(_ options: Options) throws -> Int32 {
        let service = try Service(screenshots: options.screenshots, log: Terminal.log)
        Terminal.log("starting v\(Config.version) (policy mode: \(service.policy.mode), "
            + "policy: \(Config.policyPath()))")
        // Hosts stop a server with SIGTERM: stop the kernel, then leave.
        Signals.onTermination { service.abandon() }
        let server = StdioServer(service, log: Terminal.log)
        let finished = server.run()
        // A call still running holds the bridge: it is not waited for.
        if finished { service.shutdown() } else { service.abandon() }
        return 0
    }

    /// Make the `Service` for `cua --http`: the caller is a TCP peer, possibly on
    /// another machine, so there is no local process chain (`hosts` is empty and
    /// only `Hosts.known` applies).
    static func makeHTTPService(screenshots: String?, log: Service.Log? = HTTP.Server.logLine) throws -> Service {
        try Service(screenshots: screenshots, log: log, oneShot: true, hosts: [])
    }

    static func serveHTTP(_ options: Options) throws -> Int32 {
        let (resolved, problem) = HTTP.resolvePort(options.port)
        guard let port = resolved else {
            Terminal.err("error: \(problem ?? "")")
            return 2
        }
        let (address, trouble) = HTTP.resolveBind(options.bind)
        guard let bind = address else {
            Terminal.err("error: \(trouble ?? "")")
            return 2
        }
        HTTP.Server.rollOverLogFile()
        let token = try HTTP.loadOrCreateToken()
        // The caller is a TCP peer, possibly on another machine: no process chain,
        // `hosts` is empty and only `Hosts.known` applies.
        let service = try makeHTTPService(screenshots: options.screenshots)
        let server = HTTP.Server(port: port, bind: bind, token: token, service: service,
                                 screenshots: options.screenshots)
        Signals.watch { number in
            signal(number, SIG_DFL)
            server.stop(signal: number)
        }
        let code = try server.run()
        _exit(code)
    }

    static func installHTTP(_ options: Options) -> Int32 {
        // Installing again is how the listener is restarted: what is not named stays.
        let place = HTTP.installedPlace()
        let (resolved, problem) = HTTP.resolvePort(options.port, installed: place.port)
        guard let port = resolved else {
            Terminal.err("error: \(problem ?? "")")
            return 2
        }
        let (address, trouble) = HTTP.resolveBind(options.bind, installed: place.bind)
        guard let bind = address else {
            Terminal.err("error: \(trouble ?? "")")
            return 2
        }
        let (ok, answer, detail) = HTTP.installAgent(port: port, bind: bind, Terminal.log)
        if ok, let answer {
            Terminal.out(JSON.dumps(answer, indent: 2))
            return 0
        }
        Terminal.err(detail)
        return 1
    }

    /// The token the user wants, from stdin and never from an argument, where `ps`
    /// and the shell's history would keep it: typed unseen at a terminal, else read
    /// to the end, less the newline a line ends with.
    static func readToken() -> [UInt8]? {
        if isatty(STDIN_FILENO) != 0 {
            var typed = [CChar](repeating: 0, count: HTTP.tokenLengths.upperBound + 2)
            guard readpassphrase("New token (not shown): ", &typed, typed.count, RPP_ECHO_OFF) != nil else {
                return nil
            }
            return Array(String(cString: typed).utf8)
        }
        var bytes = [UInt8](FileHandle.standardInput.readDataToEndOfFile().prefix(4096))
        if bytes.last == 0x0A { bytes.removeLast() }
        if bytes.last == 0x0D { bytes.removeLast() }
        return bytes
    }

    static func replaceHTTPToken(custom: Bool) -> Int32 {
        var token: [UInt8]?
        if custom {
            guard let read = readToken() else {
                Terminal.err("error: no token was given")
                return 2
            }
            if let problem = HTTP.tokenProblem(read) {
                Terminal.err("error: \(problem)")
                return 2
            }
            token = read
        }
        let (ok, answer, detail) = HTTP.replaceToken(token, Terminal.log)
        if ok, let answer {
            Terminal.out(JSON.dumps(answer, indent: 2))
            return 0
        }
        Terminal.err(detail)
        return 1
    }

    static func removeHTTP() -> Int32 {
        let (ok, detail) = HTTP.uninstallAgent(Terminal.log)
        if ok {
            Terminal.out(detail)
            return 0
        }
        Terminal.err(detail)
        return 1
    }

    static func listTools() -> Int32 {
        let tools = Catalogue.tools.map { tool in
            tool.filter { ["name", "description", "inputSchema"].contains($0.key) }
        }
        Terminal.out(JSON.dumps(["server": ["name": StdioServer.name, "version": Config.version], "tools": tools],
                                indent: 2))
        return 0
    }

    // MARK: one tool from the command line

    /// (tool arguments, nil), or (nil, what is wrong with the invocation).
    static func toolArguments(_ tool: String, _ options: Options) -> ([String: Any]?, String?) {
        var raw = options.json
        if raw == nil || raw == "-" { raw = isatty(STDIN_FILENO) == 0 ? Terminal.input() : "" }
        let text = (raw ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        var arguments: [String: Any] = [:]
        if !text.isEmpty {
            guard let parsed = JSON.parse(text) else { return (nil, "--json is not valid JSON") }
            guard let object = parsed as? [String: Any] else { return (nil, "--json must be a JSON object") }
            arguments = object
        }
        guard Catalogue.names.contains(tool) else {
            return (nil, "unknown tool '\(tool)'. Known: \(Catalogue.names.sorted().joined(separator: ", "))")
        }
        return (arguments, nil)
    }

    /// Run one tool and shape its result for the command line: each image is written
    /// to a file and replaced by its path, because a screenshot in base64 is useless
    /// on a terminal and wasteful in a transcript.
    static func toolPayload(_ service: Service, _ tool: String, _ arguments: [String: Any]) -> [String: Any] {
        let result = service.handleToolCall(tool, arguments)
        let keep = service.policy.screenshotsKeep
        let content = (result["content"] as? [[String: Any]] ?? []).map { block in
            block["type"] as? String == "image" ? Screenshots.spill(block, tool: tool, keep: keep) : block
        }
        return ["tool": tool, "isError": JSON.truthy(result["isError"]), "content": content]
    }

    /// One tool, the way an agent that can only run commands calls it. The resident
    /// process serves it when there is one to be had; otherwise this process does.
    static func call(_ tool: String, _ options: Options) throws -> Int32 {
        let (arguments, problem) = toolArguments(tool, options)
        guard let arguments else {
            Terminal.err("error: \(problem ?? "")")
            return 2
        }
        var reply: [String: Any]?
        do {
            reply = try Daemon.call(["tool": tool, "arguments": arguments,
                                     "screenshots": options.screenshots ?? NSNull()])
        } catch let lost as Daemon.Lost {
            reply = ["failed": lost.message]
        }
        let payload: [String: Any]
        if let reply {
            if let ended = reply["exit"] {
                Terminal.err(Service.string(ended))
                return 1
            }
            payload = reply["payload"] as? [String: Any] ?? [
                "tool": tool, "isError": true,
                "content": [["type": "text", "text": JSON.truthy(reply["failed"])
                    ? Service.string(reply["failed"]) : "no answer"]],
            ]
        } else {
            // No daemon for this call: bring up a bridge of our own.
            let service = try Service(screenshots: options.screenshots, log: Terminal.log, oneShot: true)
            Signals.onTermination { service.abandon() }
            payload = toolPayload(service, tool, arguments)
            service.shutdown()
        }
        Terminal.out(JSON.dumps(payload, indent: 2))
        return JSON.truthy(payload["isError"]) ? 1 : 0
    }

    /// One daemon request, judged by the apps its sender runs in (`hosts`, which the
    /// daemon worked out from the kernel's word on who is at the other end). Never by
    /// the daemon's own, which are those of whoever happened to start it; and nothing
    /// carries over to the next request.
    static func daemonHandler(for service: Service) -> ([String: Any], [HostApp]) -> [String: Any] {
        { request, hosts in
            service.caller = .hosted(hosts)
            defer { service.caller = .nobody }
            do {
                try service.refreshPolicy(screenshots: request["screenshots"] as? String)
            } catch {
                // A broken policy file ends the call, not the daemon.
                return ["exit": (error as? EngineError)?.message ?? error.localizedDescription]
            }
            return ["payload": toolPayload(service, Service.string(request["tool"]),
                                           request["arguments"] as? [String: Any] ?? [:])]
        }
    }

    /// Serve `--call` requests over the state directory's socket until idle. Each
    /// request is a one-off call that happens to find the bridge open: the policy is
    /// read again and nothing approved in memory carries over.
    static func daemon() throws -> Int32 {
        let service = try Service(log: Terminal.log, oneShot: true, hosts: [])
        service.caller = .nobody
        let resident = Daemon.Resident(handle: daemonHandler(for: service), log: Terminal.log)
        Signals.watch { _ in resident.leave() }
        let code = resident.run()
        service.shutdown()
        // Connection threads may still sit in a read: leave without waiting for them.
        _exit(code)
    }

    // MARK: checks

    /// Check every prerequisite, the signed connection included, and leave nothing
    /// running. The service exits when its last client leaves; one that was started
    /// only to see whether its socket answers has never had a client and would stay
    /// up for good, so going through the bridge is both the real test and what lets
    /// it go.
    static func preflight(_ options: Options) throws -> Int32 {
        var info = try Guard.preflight(Terminal.log)
        let service = try Service(screenshots: options.screenshots, log: Terminal.log, oneShot: true)
        Signals.onTermination { service.abandon() }
        let probe = service.probe()
        service.shutdown()
        let bridge = (probe["bridge"] as? String) ?? ""
        let reachable = JSON.truthy(probe["appServerReachable"])
        info["bridge"] = bridge
        info["app_server"] = reachable ? "reachable" : "not reachable"
        for key in info.keys.sorted() {
            Terminal.out(key.padding(toLength: max(14, key.count), withPad: " ", startingAt: 0) + " " + (info[key] ?? ""))
        }
        return bridge == "running" && reachable ? 0 : 1
    }

    static func status(_ options: Options) throws -> Int32 {
        let service = try Service(screenshots: options.screenshots, log: Terminal.log, oneShot: true)
        Signals.onTermination { service.abandon() }
        defer { service.shutdown() }
        Terminal.out(JSON.dumps(service.status(), indent: 2, ensureASCII: true))
        return 0
    }
}

/// What a test holds against the Python engine's own: the two must agree on these
/// for as long as both exist. Each prints exactly what is compared and nothing else.
///
/// None of them can approve anything or reach an app. Where a dialog would be shown
/// there is none and the answer is "unavailable"; where a request would go to the
/// service it goes to a list that is printed.
enum DebugDump {
    static func run(_ name: String) throws -> Int32 {
        if let code = manage(name) { return code }
        switch name {
        case "constants":
            Terminal.out(JSON.dumps([
                "version": Config.version, "apiVersion": Config.apiVersion, "agentLabel": Guard.agentLabel,
                "consoleBundleID": Config.consoleBundleID, "socket": Config.socketPath(),
                "stateDir": Config.stateDir(), "policyPath": Config.policyPath(),
                "lockPath": ApprovalLock.path, "serviceBasePath": Guard.serviceBasePath,
                "instructions": Catalogue.instructions,
            ], indent: 2))
        case "agent-plist":
            Terminal.write(Guard.agentPlistText())
        case "bridge":
            Terminal.write(NodeRepl.bridgeSource())
        case "state-text":
            Terminal.write(StateText.oneLinePerNode(Terminal.input()))
        case "hint":
            let asked = JSON.object(Terminal.input()) ?? [:]
            let message = (asked["message"] as? String) ?? ""
            let hint = Hints.text(for: message, app: asked["app"])
            Terminal.out(JSON.dumps(["text": hint ?? NSNull()] as [String: Any]))
        case "state-narrow":
            let asked = JSON.object(Terminal.input()) ?? [:]
            do {
                let (query, limit) = try StateText.parseNarrowing(asked)
                let text = (asked["text"] as? String) ?? ""
                Terminal.out(JSON.dumps(["text": StateText.narrowed(text, query: query, limit: limit)]))
            } catch let error as EngineError {
                Terminal.err(error.message)
                return 2
            }
        case "policy":
            Terminal.out(JSON.dumps(plain(try Policy.from(JSON.parse(Terminal.input()))), indent: 2))
        case "authorize":
            // {"policy": {...}, "target": {...}, "app": "..."}: what `authorize` decides.
            noDialog()
            let asked = JSON.object(Terminal.input()) ?? [:]
            var policy = try Policy.from(asked["policy"])
            do {
                let grant = try Authorization.authorize(&policy, target(asked["target"]),
                                                        (asked["app"] as? String) ?? "", hosts: [])
                Terminal.out(JSON.dumps(["grant": grant]))
            } catch EngineError.denied(let why) {
                Terminal.out(JSON.dumps(["denied": why]))
            }
        case "host-decide":
            return hostDecide()
        case "policy-text":
            // {"text": the file as it is, "name", "entry", "section"}: the file as it
            // would be with the entry on that list. Nothing is read or written.
            let asked = JSON.object(Terminal.input()) ?? [:]
            guard let stored = OrderedJSON.parse((asked["text"] as? String) ?? "{}") else {
                throw EngineError.fatal("codex-computer-use: not valid JSON")
            }
            let changed = try PolicyFile.adding((asked["entry"] as? String) ?? "", to: (asked["name"] as? String) ?? "",
                                                section: asked["section"] as? String, in: stored)
            Terminal.write(try changed.map { try PolicyFile.text(of: $0).0 } ?? "")
        case "dialog-text":
            // {"subject", "minutes", "language"}: what the system dialog would say.
            let asked = JSON.object(Terminal.input()) ?? [:]
            let words = Dialog.texts[(asked["language"] as? String) ?? "en"] ?? Dialog.texts["en"]!
            let minutes = (asked["minutes"] as? Int) ?? 30
            Terminal.out(JSON.dumps([
                "title": words.title, "buttons": Dialog.buttons(minutes, words),
                "message": Dialog.message(asked["subject"] as? [String: Any] ?? [:], minutes: minutes, words),
            ], indent: 2))
        case "calls":
            return try calls()
        case "browser-helpers", "url-hosts", "host-patterns", "browser-policy", "browser-discovery", "browser-client":
            return try browser(name)
        case "http-decide":
            let asked = JSON.object(Terminal.input()) ?? [:]
            let raw = Data(base64Encoded: (asked["request"] as? String) ?? "", options: .ignoreUnknownCharacters) ?? Data()
            let port = (asked["port"] as? NSNumber)?.intValue ?? HTTP.defaultPort
            let token = Array(((asked["token"] as? String) ?? "").utf8)
            // The address the connection is taken to have come in on.
            let address = (asked["address"] as? String) ?? HTTP.defaultBind
            switch HTTP.decide(raw, address: address, port: port, token: token) {
            case .refused(let answer, _), .accepted(let answer):
                Terminal.out(JSON.dumps(["status": answer.status, "headers": answer.headerMap,
                                         "body": answer.body], indent: 2))
            case .dispatch(let message, _, _, _):
                Terminal.out(JSON.dumps(["dispatch": message], indent: 2))
            }
        case "http-agent-plist":
            let input = Terminal.input().trimmingCharacters(in: .whitespacesAndNewlines)
            let asked = input.isEmpty ? [:] : (JSON.object(input) ?? [:])
            let port: Int
            if let rawPort = asked["port"] {
                guard case .int(let number) = JSON.kind(rawPort), HTTP.portRange.contains(Int(number)) else {
                    Terminal.err("error: port must be a whole number in 1024...65535")
                    return 2
                }
                port = Int(number)
            } else {
                port = HTTP.defaultPort
            }
            var bind = HTTP.defaultBind
            if let rawBind = asked["bind"] {
                guard let named = (rawBind as? String).flatMap(HTTP.parseBind) else {
                    Terminal.err("error: bind must be an IPv4 address")
                    return 2
                }
                bind = named
            }
            Terminal.out(JSON.dumps(["path": HTTP.agentPlistPath(),
                                     "plist": HTTP.agentPlistText(port: port, bind: bind)], indent: 2))
        case "asked-again":
            // A start launchd never heard of, which is what a kickstart it did not act
            // on leaves behind: the wait has to notice and ask again. One client then
            // comes and goes, so that the service goes too.
            let (installed, detail) = Guard.installAgent()
            guard installed, !Guard.socketConnectable() else {
                Terminal.err("error: " + (installed ? "the service is already up, so there is nothing to see" : detail))
                return 1
            }
            var said: [String] = []
            let started = Date()
            let up = Guard.waitForSocket(Guard.startupGrace, asked: true) { said.append($0) }
            let seconds = (Date().timeIntervalSince(started) * 100).rounded() / 100
            let service = try Service(oneShot: true)
            _ = service.probe()
            service.shutdown()
            Terminal.out(JSON.dumps(["up": up, "seconds": seconds, "askedAgain": said.count]))
        default:
            if let code = try VendorDump.run(name) { return code }
            Terminal.err("error: nothing to dump under '\(name)'")
            return 2
        }
        return 0
    }

    /// No dialog is put on the screen from here, and none is taken for an answer.
    static func noDialog() {
        Dialog.consoleBundles = { [] }
        Dialog.systemDialog = { _, _, _ in .unavailable }
    }

    static func target(_ named: Any?) -> Target {
        let named = named as? [String: Any] ?? [:]
        return Target(bundleID: (named["bundle_id"] as? String) ?? "", displayName: (named["display_name"] as? String) ?? "",
                      appPath: named["app_path"] as? String, risk: named["risk"], warning: named["warning"] as? String)
    }

    /// {"calls": [{"tool", "arguments"}], "replies": {request type: [reply, …]},
    /// "ascii": whether a plain keyboard layout is selected}: the tools run against a
    /// list instead of the service, and what they would have sent is printed with
    /// what they answered. The policy is the policy file's, as for a real call. The
    /// browser tools get a browser that answers from a list too ("browser", see
    /// `listedBrowser`), and what they asked of it is printed as well.
    static func calls() throws -> Int32 {
        noDialog()
        let asked = JSON.object(Terminal.input()) ?? [:]
        Typing.keyboardGiven = JSON.truthy(asked["ascii"])
        var replies = asked["replies"] as? [String: [Any]] ?? [:]
        var sent: [[String: Any]] = []
        let service = try Service(oneShot: JSON.truthy(asked["one_shot"]), hosts: [])
        let browser = listedBrowser(asked, for: service)
        service.transport = { type, payload, _ in
            sent.append(["type": type, "payload": payload])
            var queued = replies[type] ?? []
            // The last reply of a kind is given again for as long as it is asked for.
            let reply: Any? = queued.count > 1 ? queued.removeFirst() : queued.first
            replies[type] = queued
            return reply as? [String: Any] ?? ["ok": true, "result": NSNull()]
        }
        var results: [Any] = []
        for call in asked["calls"] as? [[String: Any]] ?? [] {
            let tool = (call["tool"] as? String) ?? ""
            // focus_app would bring a real app to the front, and the status a real service.
            guard !["focus_app", "computer_use_status"].contains(tool) else {
                Terminal.err("error: \(tool) is not run from here")
                return 2
            }
            results.append(service.handle(["name": tool, "arguments": call["arguments"] ?? NSNull()]))
        }
        service.shutdown()
        Terminal.out(JSON.dumps(["sent": sent, "results": results, "browser": browser.calls], indent: 2))
        return 0
    }

    /// A policy in the shape the policy file and the Python engine give it.
    static func plain(_ policy: Policy) -> [String: Any] {
        [
            "mode": policy.mode, "allow": policy.allow, "deny": policy.deny, "screen_deny": policy.screenDeny,
            "approvals": ["persist": policy.approvalsPersist, "timeout": policy.approvalsTimeout,
                          "temporary_minutes": policy.temporaryMinutes] as [String: Any],
            "audit": ["enabled": policy.auditEnabled, "path": policy.auditPath ?? NSNull()] as [String: Any],
            "screenshots": policy.screenshots, "screenshots_keep": policy.screenshotsKeep,
            "browser": ["read": policy.browserRead, "write": policy.browserWrite, "deny": policy.browserDeny],
        ]
    }

    /// Pure host-chain and refusal check from stdin JSON only; never inspects real processes.
    static func hostDecide() -> Int32 {
        guard let asked = JSON.object(Terminal.input()) else {
            Terminal.err("error: host-decide expects a JSON object on stdin")
            return 2
        }
        guard case .int(let rawStart) = JSON.kind(asked["start"]),
              let start = Int32(exactly: rawStart) else {
            Terminal.err("error: start must be a 32-bit integer pid")
            return 2
        }
        guard let rawProcesses = asked["processes"] as? [Any] else {
            Terminal.err("error: processes must be a list of process objects")
            return 2
        }
        var table: [Int32: (parent: Int32, path: String?)] = [:]
        for item in rawProcesses {
            guard let entry = item as? [String: Any],
                  case .int(let rawPid) = JSON.kind(entry["pid"]),
                  let pid = Int32(exactly: rawPid),
                  case .int(let rawParent) = JSON.kind(entry["parent"]),
                  let parent = Int32(exactly: rawParent) else {
                Terminal.err("error: each process must have integer pid and parent")
                return 2
            }
            var path: String?
            if let rawPath = entry["path"], !(rawPath is NSNull) {
                guard let text = rawPath as? String else {
                    Terminal.err("error: process path must be a string or null")
                    return 2
                }
                path = text
            }
            table[pid] = (parent: parent, path: path)
        }
        var identifiers: [String: String?] = [:]
        if let rawIdentifiers = asked["identifiers"] {
            guard let map = rawIdentifiers as? [String: Any] else {
                Terminal.err("error: identifiers must be an object")
                return 2
            }
            for (bundle, value) in map {
                if value is NSNull {
                    identifiers[bundle] = .some(nil)
                } else if let text = value as? String {
                    identifiers[bundle] = text.isEmpty ? .some(nil) : text
                } else {
                    Terminal.err("error: each identifier must be a string or null")
                    return 2
                }
            }
        }
        let hasTarget = asked["target"] != nil && !(asked["target"] is NSNull)
        let hasApp = asked["app"] != nil && !(asked["app"] is NSNull)
        var parsedTarget: Target?
        var parsedApp = ""
        if hasTarget || hasApp {
            guard let rawTarget = asked["target"] as? [String: Any] else {
                Terminal.err("error: target must be an object")
                return 2
            }
            var bundleID = ""
            if let rawBundle = rawTarget["bundleID"] {
                guard let text = rawBundle as? String else {
                    Terminal.err("error: target.bundleID must be a string")
                    return 2
                }
                bundleID = text
            }
            var displayName = ""
            if let rawName = rawTarget["displayName"] {
                guard let text = rawName as? String else {
                    Terminal.err("error: target.displayName must be a string")
                    return 2
                }
                displayName = text
            }
            var appPath: String?
            if let rawPath = rawTarget["appPath"], !(rawPath is NSNull) {
                guard let text = rawPath as? String else {
                    Terminal.err("error: target.appPath must be a string or null")
                    return 2
                }
                appPath = text.isEmpty ? nil : text
            }
            if hasApp {
                guard let text = asked["app"] as? String else {
                    Terminal.err("error: app must be a string")
                    return 2
                }
                parsedApp = text
            }
            parsedTarget = Target(bundleID: bundleID, displayName: displayName, appPath: appPath,
                                  risk: nil, warning: nil)
        }

        let kept = (Hosts.lookup, Hosts.identifier)
        defer { (Hosts.lookup, Hosts.identifier) = kept }
        Hosts.lookup = { table[$0] }
        Hosts.identifier = { identifiers[$0] ?? nil }

        // `hosts` is null when the chain cannot be followed. `refused` is what
        // `authorize` would say: `name` and `hosting` are null when it is not about
        // one particular host.
        let hosts = Hosts.ancestors(of: start)
        let listed: [[String: Any]]? = hosts?.map { ["path": $0.path, "bundleID": $0.bundleID, "name": $0.name] }
        var answer: [String: Any] = ["hosts": listed ?? NSNull()]
        if let target = parsedTarget {
            if let objection = Hosts.objection(to: target, typed: parsedApp, hosts: hosts) {
                answer["refused"] = [
                    "name": objection.name ?? NSNull(),
                    "hosting": objection.hosting ?? NSNull(),
                    "message": objection.message,
                ] as [String: Any]
            } else {
                answer["refused"] = NSNull()
            }
        }
        Terminal.out(JSON.dumps(answer, indent: 2))
        return 0
    }
}
