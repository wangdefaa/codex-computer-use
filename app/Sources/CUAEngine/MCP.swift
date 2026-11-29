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
final class StdioServer {
    static let protocols = MCP.protocols
    static let name = MCP.name

    private let service: Service
    private let log: Service.Log?
    private let output = NSLock()
    private let waiting = NSCondition()
    private var queue: [[String: Any]?] = []
    private let finished = DispatchSemaphore(value: 0)

    init(_ service: Service, log: Service.Log? = nil) {
        self.service = service
        self.log = log
    }

    // MARK: in and out

    private func write(_ message: [String: Any]) {
        output.lock()
        defer { output.unlock() }
        Terminal.write(JSON.dumps(message) + "\n")
    }

    private func put(_ message: [String: Any]?) {
        waiting.lock()
        queue.append(message)
        waiting.signal()
        waiting.unlock()
    }

    private func take() -> [String: Any]? {
        waiting.lock()
        defer { waiting.unlock() }
        while queue.isEmpty { waiting.wait() }
        return queue.removeFirst()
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

    private func work() {
        while let message = take() {
            guard let method = message["method"] as? String, !method.isEmpty,
                  !method.hasPrefix("notifications/") else { continue }
            answer(message, method)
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
