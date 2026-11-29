import Foundation

/// Client for the signed `node_repl` that comes with the runtime.
///
/// `node_repl` is a stdio MCP server with one tool, `js`, and a JavaScript kernel
/// that lasts as long as it does. It is the hop to `computeruse.sock`: the socket
/// only accepts peers whose code signature satisfies the service's
/// `SkyIPCRequirement`, and `node_repl` (OpenAI's team, the service's application
/// group) is such a peer. This process is not, and does not try to be.
///
/// Everything the kernel returns is JSON in a string, so nothing structured crosses
/// the eval boundary.
final class NodeRepl {
    typealias Log = (String) -> Void

    private let log: Log?
    private let startupTimeout: TimeInterval
    private let lock = NSLock()
    private var process: Process?
    private var input: FileHandle?
    private var nextID = 0
    private var pending: [Int: ([String: Any]) -> Void] = [:]
    private var ready = false

    init(log: Log? = nil, startupTimeout: TimeInterval = 60) {
        self.log = log
        self.startupTimeout = startupTimeout
    }

    // MARK: the process

    /// The environment for `node_repl`.
    ///
    /// `CODEX_CLI_PATH` is dropped: with it node_repl starts its kernel under
    /// `sandbox-exec`, which cannot be nested inside another seatbelt sandbox (an
    /// agent that sandboxes its own subprocesses, say). Nothing here needs the Codex
    /// CLI, only the `js` tool and `node:net`. CUA_MCP_KEEP_CODEX_CLI=1 keeps it.
    static func environment(minimal: Bool = false, from environment: [String: String] = Config.environment)
        -> [String: String] {
        let (_, extra) = Config.nodeReplCommand()
        var merged = environment.merging(extra) { _, ours in ours }
        // An exported NODE_REPL_* / CODEX_HOME wins, so the runtime can be pointed
        // somewhere else without editing anything.
        for key in extra.keys where key.hasPrefix("NODE_REPL_") || key == "CODEX_HOME" {
            if let exported = environment[key] { merged[key] = exported }
        }
        if merged["CODEX_HOME"] == nil { merged["CODEX_HOME"] = Config.codexHome }
        if (environment["CUA_MCP_KEEP_CODEX_CLI"] ?? "").isEmpty { merged["CODEX_CLI_PATH"] = nil }
        if minimal {
            merged = merged.filter { $0.key.hasPrefix("NODE_REPL_") || $0.key == "CODEX_HOME" }
            merged["NODE_REPL_TRUSTED_SERVICES"] = nil
        }
        return merged
    }

    @discardableResult
    func start() throws -> NodeRepl {
        guard let command = Config.nodeReplCommand().0 else {
            throw EngineError.runtime("the runtime (the signed `node_repl`) is not installed in "
                + Config.vendorHomeTree)
        }
        do {
            do {
                try spawn(command, NodeRepl.environment())
            } catch let failure as EngineError where NodeRepl.isSandboxFailure(failure.message) {
                log?("node_repl kernel died under sandbox-exec; retrying with a minimal env")
                close()
                try spawn(command, NodeRepl.environment(minimal: true))
            }
        } catch {
            // One that did not come up is not left running behind the error.
            close()
            throw error
        }
        return self
    }

    private func spawn(_ command: String, _ environment: [String: String]) throws {
        log?("spawning node_repl: \(command)")
        let child = Process()
        child.executableURL = URL(fileURLWithPath: command)
        child.environment = environment
        let stdin = Pipe(), stdout = Pipe()
        child.standardInput = stdin
        child.standardOutput = stdout
        // What node_repl says about itself is not ours to keep.
        child.standardError = FileHandle.nullDevice
        do { try child.run() } catch {
            throw EngineError.runtime("could not start node_repl (\(command)): \(error.localizedDescription)")
        }
        lock.lock()
        process = child
        input = stdin.fileHandleForWriting
        lock.unlock()
        let reader = Thread { [weak self] in self?.readLoop(child, stdout.fileHandleForReading) }
        reader.name = "node_repl reader"
        reader.start()

        let response = try send([
            "jsonrpc": "2.0",
            "method": "initialize",
            "params": [
                "protocolVersion": "2025-06-18",
                "capabilities": [String: Any](),
                "clientInfo": ["name": "codex-computer-use", "version": Config.version],
            ] as [String: Any],
        ], timeout: startupTimeout)
        if let error = response["error"] {
            throw EngineError.runtime("node_repl initialize failed: \(JSON.dumps(error))")
        }
        try? write(["jsonrpc": "2.0", "method": "notifications/initialized", "params": [String: Any]()])
        try installBridge()
        ready = true
    }

    func close() {
        ready = false
        lock.lock()
        let child = process
        lock.unlock()
        guard let child, child.isRunning else { return }
        child.terminate()
        let deadline = Date().addingTimeInterval(5)
        while child.isRunning, Date() < deadline { usleep(20_000) }
        if child.isRunning { kill(child.processIdentifier, SIGKILL) }
    }

    /// `close()` without the lock and with a shorter wait, for when a signal ends
    /// the process while a call may be holding the lock.
    func stopNow() {
        guard let child = process, child.isRunning else { return }
        child.terminate()
        let deadline = Date().addingTimeInterval(2)
        while child.isRunning, Date() < deadline { usleep(20_000) }
        if child.isRunning { kill(child.processIdentifier, SIGKILL) }
    }

    func alive() -> Bool {
        lock.lock()
        defer { lock.unlock() }
        return process?.isRunning ?? false
    }

    // MARK: transport

    private func readLoop(_ child: Process, _ output: FileHandle) {
        var buffer = Data()
        while true {
            let chunk = output.availableData
            if chunk.isEmpty { break }
            buffer.append(chunk)
            while let newline = buffer.firstIndex(of: 0x0A) {
                let line = buffer.subdata(in: buffer.startIndex..<newline)
                buffer.removeSubrange(buffer.startIndex...newline)
                guard let message = JSON.parse(line) as? [String: Any],
                      let id = (message["id"] as? NSNumber)?.intValue else { continue }
                lock.lock()
                let slot = pending.removeValue(forKey: id)
                lock.unlock()
                slot?(message)
            }
        }
        failPending(child)
    }

    /// node_repl is gone: wake every waiter now and not at its timeout. `start()` may
    /// have started another on this object, so a reader only fails the requests of
    /// the process it was reading from.
    private func failPending(_ child: Process) {
        lock.lock()
        guard child === process else { lock.unlock(); return }
        let slots = Array(pending.values)
        pending.removeAll()
        lock.unlock()
        for slot in slots { slot(["error": ["message": "node_repl exited before answering"]]) }
    }

    private func write(_ payload: [String: Any]) throws {
        lock.lock()
        let running = process?.isRunning ?? false, handle = input
        lock.unlock()
        guard running, let handle else { throw EngineError.runtime("node_repl is not running") }
        do {
            try handle.write(contentsOf: Data((JSON.dumps(payload, ensureASCII: true) + "\n").utf8))
        } catch {
            throw EngineError.runtime("node_repl is not running")
        }
    }

    private final class Box { var message: [String: Any] = [:] }

    private func send(_ payload: [String: Any], timeout: TimeInterval) throws -> [String: Any] {
        let done = DispatchSemaphore(value: 0), box = Box()
        lock.lock()
        nextID += 1
        let id = nextID
        pending[id] = { message in
            box.message = message
            done.signal()
        }
        lock.unlock()
        var message = payload
        message["id"] = id
        do { try write(message) } catch {
            lock.lock()
            pending[id] = nil
            lock.unlock()
            throw error
        }
        if done.wait(timeout: .now() + timeout) == .timedOut {
            lock.lock()
            pending[id] = nil
            lock.unlock()
            throw EngineError.runtime("node_repl request timed out after \(Int(timeout))s: "
                + ((payload["method"] as? String) ?? ""))
        }
        return box.message
    }

    // MARK: the bridge

    /// bridge.js with the socket and the protocol version written in. The
    /// placeholders stand quoted in the template, so each whole literal is replaced.
    static func bridgeSource() -> String {
        String(decoding: PackageResources.bridge_js, as: UTF8.self)
            .replacingOccurrences(of: "\"__SOCKET_PATH__\"", with: JSON.literal(Config.socketPath()))
            .replacingOccurrences(of: "\"__API_VERSION__\"", with: JSON.literal(Config.apiVersion))
    }

    private func installBridge() throws {
        let result = try evaluate(NodeRepl.bridgeSource(), timeout: 60, title: "install Computer Use bridge")
        guard result.contains("bridge-ready") else {
            throw EngineError.runtime("bridge install failed: \(result.prefix(400))")
        }
    }

    private func evaluate(_ code: String, timeout: TimeInterval, title: String) throws -> String {
        let response = try send([
            "jsonrpc": "2.0",
            "method": "tools/call",
            "params": [
                "name": "js",
                "arguments": [
                    "code": code,
                    "title": String(title.prefix(80)),
                    "timeout_ms": Int(min(max(timeout * 1000, 1000), 600_000)),
                ] as [String: Any],
            ] as [String: Any],
        ], timeout: timeout + 30)
        if let error = response["error"] {
            throw EngineError.runtime("node_repl eval error: \(JSON.dumps(error).prefix(400))")
        }
        let result = response["result"] as? [String: Any] ?? [:]
        let text = (result["content"] as? [Any] ?? []).compactMap { block -> String? in
            guard let block = block as? [String: Any], block["type"] as? String == "text" else { return nil }
            return (block["text"] as? String) ?? ""
        }.joined(separator: "\n")
        if JSON.truthy(result["isError"]) {
            throw EngineError.runtime("node_repl tool failed: \(text.prefix(400))")
        }
        return text
    }

    // MARK: what the rest calls

    /// Run JavaScript in the kernel and return whatever it wrote.
    func eval(_ code: String, timeout: TimeInterval = 60, title: String = "js") throws -> String {
        try evaluate(code, timeout: timeout, title: title)
    }

    func ping(timeout: TimeInterval = 8) throws -> [String: Any] {
        try jsonCall("pingJson", [String(Int(timeout * 1000))], timeout)
    }

    func request(_ type: String, _ payload: [String: Any], timeout: TimeInterval = 120) throws -> [String: Any] {
        try jsonCall("callJson", [JSON.literal(type), JSON.literal(JSON.dumps(payload, ensureASCII: true)),
                                  String(Int(timeout * 1000))], timeout)
    }

    private func jsonCall(_ method: String, _ arguments: [String], _ timeout: TimeInterval) throws -> [String: Any] {
        if !ready, method != "pingJson" { throw EngineError.runtime("node_repl bridge is not installed") }
        let code = "nodeRepl.write(await globalThis.__cua.\(method)(\(arguments.joined(separator: ", "))))"
        let text = try evaluate(code, timeout: timeout, title: "cua \(method)")
        guard let reply = JSON.object(text) else {
            throw EngineError.runtime("bridge returned non-JSON: \(text.prefix(400))")
        }
        return reply
    }

    static func isSandboxFailure(_ text: String) -> Bool {
        text.contains("kernel exited unexpectedly") || text.contains("macos_sandbox_failed")
            || text.contains("trusted Node process exited unexpectedly")
    }
}
