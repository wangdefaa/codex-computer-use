import Foundation

/// The protocol handlers shared by MCP over stdio and MCP over HTTP.
enum MCP {
    static let protocols = ["2025-06-18", "2025-03-26", "2024-11-05"]
    static let name = "codex-computer-use"

    static func dispatch(_ method: String, _ params: [String: Any], service: Service) throws -> [String: Any] {
        switch method {
        case "tools/list": return ["tools": Catalogue.tools]
        case "tools/call": return service.handle(params)
        case "ping": return [:]
        case "initialize":
            let requested = params["protocolVersion"] as? String
            return [
                "protocolVersion": requested.flatMap { protocols.contains($0) ? $0 : nil } ?? protocols[0],
                "capabilities": ["tools": ["listChanged": false]],
                "serverInfo": ["name": name, "version": Config.version],
                "instructions": Catalogue.instructions,
            ]
        // Neither is among the capabilities; answered empty all the same.
        case "resources/list": return ["resources": [Any]()]
        case "prompts/list": return ["prompts": [Any]()]
        default: throw EngineError.runtime("method not found: \(method)")
        }
    }

    /// Answer a JSON-RPC request (`id` may be any JSON value, `NSNull` included) with
    /// the exact result or `-32603` error envelope both MCP transports write. `log`
    /// gets the method's name with a failure: the stdio server's goes to its host's
    /// stderr; the HTTP server passes none, since its log is a file anyone who holds
    /// the token could then write lines into.
    static func response(id: Any, method: String, params: [String: Any],
                         service: Service, log: Service.Log? = nil) -> [String: Any] {
        do {
            let result = try dispatch(method, params, service: service)
            return ["jsonrpc": "2.0", "id": id, "result": result]
        } catch {
            let why = (error as? EngineError)?.message ?? error.localizedDescription
            log?("handler error for \(method): \(why)")
            return ["jsonrpc": "2.0", "id": id, "error": ["code": -32603, "message": why] as [String: Any]]
        }
    }
}

/// MCP over stdio: one JSON-RPC 2.0 message a line.
///
/// Just enough of the Model Context Protocol to be a well-behaved server for any
/// host: initialize, tools/list, tools/call, ping. Messages are read on one thread
/// and answered on another, one at a time, so a slow tool does not hold up the reader.
///
/// A host keeps its server for hours, and for as long as this process is connected
/// to the service, the service stays, and with it what it set up to drive the last
/// app: after the first key press that is six event taps, four of them in the way of
/// that app's own keyboard and of the pointer, and they are not taken down while
/// anyone is connected (measured, FINDINGS "CUA 服务"). So a server that has been
/// asked nothing for `idle` seconds lets go of the service, which then leaves within
/// seconds, and connects again for the next request.
final class StdioServer {
    static let protocols = MCP.protocols
    static let name = MCP.name
    static let defaultIdle = 600

    /// Seconds without a request before the service is let go of (`CUA_STDIO_IDLE`);
    /// 0 for never.
    static func idleSeconds(_ environment: [String: String] = Config.environment) -> Int {
        let raw = (environment["CUA_STDIO_IDLE"] ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        guard !raw.isEmpty, let seconds = Double(raw), seconds.isFinite else { return defaultIdle }
        return Int(min(max(seconds, 0), Daemon.longestIdle))
    }

    private let service: Service
    private let log: Service.Log?
    private let output = NSLock()
    private let waiting = NSCondition()
    private var queue: [[String: Any]?] = []
    private let finished = DispatchSemaphore(value: 0)
    private let idle: TimeInterval
    private let rest: () -> Void
    /// Both belong to the thread that answers: whether anything was asked since the
    /// service was last let go of, and when the last answer was done.
    private var asked = false
    private var lastAnswer = Date()

    init(_ service: Service, log: Service.Log? = nil, idle: TimeInterval = TimeInterval(StdioServer.idleSeconds()),
         rest: (() -> Void)? = nil) {
        self.service = service
        self.log = log
        self.idle = idle
        self.rest = rest ?? { service.shutdown() }
    }

    // MARK: in and out

    private func write(_ message: [String: Any]) {
        output.lock()
        defer { output.unlock() }
        Terminal.write(JSON.dumps(message) + "\n")
    }

    func put(_ message: [String: Any]?) {
        waiting.lock()
        queue.append(message)
        waiting.signal()
        waiting.unlock()
    }

    /// The next message. If none comes for `idle` seconds after the last answer, the
    /// service is let go of first: here, on the thread that answers, so never in the
    /// middle of a request.
    private func take() -> [String: Any]? {
        waiting.lock()
        while queue.isEmpty {
            guard idle > 0, asked else {
                waiting.wait()
                continue
            }
            if !waiting.wait(until: lastAnswer.addingTimeInterval(idle)), queue.isEmpty {
                waiting.unlock()
                asked = false
                log?("nothing asked for \(Int(idle)) s: letting go of the service")
                rest()
                waiting.lock()
            }
        }
        let next = queue.removeFirst()
        waiting.unlock()
        return next
    }

    private func read() {
        while let line = readLine(strippingNewline: true) {
            let text = line.trimmingCharacters(in: .whitespacesAndNewlines)
            if text.isEmpty { continue }
            guard let parsed = JSON.parse(text) else {
                log?("dropping non-JSON line from client")
                continue
            }
            // Anything without a method is a response: this server asks its client nothing.
            guard let message = parsed as? [String: Any], message["method"] != nil else { continue }
            put(message)
        }
        // The end queues behind every request already read, so a client that closes
        // stdin right after writing still gets its answers.
        put(nil)
    }

    func work() {
        while let message = take() {
            guard let method = message["method"] as? String, !method.isEmpty,
                  !method.hasPrefix("notifications/") else { continue }
            answer(message, method)
            asked = true
            lastAnswer = Date()
        }
        finished.signal()
    }

    private func answer(_ message: [String: Any], _ method: String) {
        let id = message["id"]
        let reply = MCP.response(id: id ?? NSNull(), method: method,
                                 params: message["params"] as? [String: Any] ?? [:], service: service, log: log)
        // Without an id nothing is owed, though the handler has run.
        if id != nil { write(reply) }
    }

    // MARK: what is answered

    func dispatch(_ method: String, _ params: [String: Any]) throws -> [String: Any] {
        try MCP.dispatch(method, params, service: service)
    }

    /// Serve until the client closes stdin. What is still being answered then gets
    /// five seconds to finish; false when it did not.
    func run() -> Bool {
        let worker = Thread { [self] in work() }
        worker.name = "mcp worker"
        worker.start()
        read()
        return finished.wait(timeout: .now() + 5) == .success
    }
}
