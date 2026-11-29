import Foundation

/// A minimal stand-in for `codex app-server --listen stdio://`.
///
/// `SkyComputerUseService` starts `<codex> app-server --listen stdio://` and speaks
/// line-delimited JSON-RPC to it. With no `codex` to find, that child dies and every
/// request fails with `-10005`. The real binary is some 314 MB and is only ever
/// asked six things, so this answers them instead:
///
///     initialize                -> {userAgent, codexHome, platformFamily, platformOs}
///     initialized               (notification, no reply)
///     getAuthStatus             -> {authMethod, authToken, requiresOpenaiAuth}
///     account/read              -> {account, requiresOpenaiAuth, workspaceRouting}
///     configRequirements/read   -> {requirements}
///     config/read               -> {config, origins}
///
/// Nothing here reads the user's credentials. `getAuthStatus` is answered with an
/// empty token, which the real server also sends whenever the caller does not ask
/// for the token, and `account/read` with no account.
///
/// What is asked and what is answered is never logged. `CUA_SHIM_DEBUG=1` logs the
/// names of the methods and nothing else.
enum AppServerShim {
    static let clientVersion = "26.1119.1002056"
    static let userAgent = "codex-computer-use/0.158.0-alpha.2.1 (Mac OS 27.0.0; arm64) "
        + "dumb (codex-computer-use; \(clientVersion))"
    static let authMethod = "none"
    static let traceMaxBytes = 64 * 1024

    static var debugging: Bool { Config.environment["CUA_SHIM_DEBUG"] == "1" }
    /// Evidence that this stand-in, and not the real CLI, served the service: the
    /// names of the methods, never what came with them. `CUA_SHIM_TRACE=0` turns it off.
    static var tracing: Bool { (Config.environment["CUA_SHIM_TRACE"] ?? "1") != "0" }

    static func tracePath() -> String {
        let state = Config.environment["CUA_MCP_STATE_DIR"].flatMap { $0.isEmpty ? nil : $0 } ?? Config.homeDir
        return Config.join(state, "appserver-shim.log")
    }

    static func trace(_ method: String) {
        guard tracing else { return }
        let path = tracePath()
        try? FileManager.default.createDirectory(
            atPath: (path as NSString).deletingLastPathComponent, withIntermediateDirectories: true)
        Files.rollOver(path, limit: traceMaxBytes)
        _ = Files.append("\(Files.stamp("yyyy-MM-dd'T'HH:mm:ss")) pid=\(getpid()) \(method)\n", to: path)
    }

    static func debug(_ text: String) {
        guard debugging else { return }
        Terminal.err("[codex-appserver-shim] \(text)")
    }

    // MARK: what is answered

    typealias Handler = (Any?) -> [String: Any]

    static let handlers: [String: Handler] = [
        "initialize": { _ in
            ["userAgent": userAgent, "codexHome": Config.codexHome, "platformFamily": "unix", "platformOs": "darwin"]
        },
        "getAuthStatus": { _ in
            ["authMethod": authMethod, "authToken": NSNull(), "requiresOpenaiAuth": true]
        },
        // `account: null` means "no account", which is the honest answer here.
        "account/read": { _ in
            ["account": NSNull(), "requiresOpenaiAuth": true, "workspaceRouting": NSNull()]
        },
        // `null`: no managed or organisation requirements, so no restrictions.
        "configRequirements/read": { _ in ["requirements": NSNull()] },
        "config/read": { _ in configRead() },
    ]

    /// A config built from the user's own config.toml. The real endpoint returns
    /// some 150 keys and an `origins` map; this returns what a caller could need
    /// for policy and lets the optional fields default.
    static func configRead() -> [String: Any] {
        let data = Toml.read(Config.codexHome + "/config.toml")
        var doc: [String: Any] = [:]
        for key in ["model", "model_provider", "approval_policy", "approvals_reviewer", "sandbox_mode",
                    "model_context_window", "model_auto_compact_token_limit", "model_reasoning_effort",
                    "service_tier", "computer_use", "browser_use"] {
            doc[key] = data[key] ?? NSNull()
        }
        for key in ["plugins", "features", "mcp_servers", "projects"] {
            doc[key] = JSON.truthy(data[key]) ? data[key]! : [String: Any]()
        }
        for key in ["desktop", "tui"] {
            doc[key] = JSON.truthy(data[key]) ? data[key]! : NSNull()
        }
        return ["config": doc, "origins": [String: Any]()]
    }

    // MARK: transport

    static func emit(_ payload: [String: Any]) {
        guard let data = try? JSONSerialization.data(withJSONObject: payload, options: [.sortedKeys]) else { return }
        // The service is gone when this cannot be written: nothing is left to answer.
        do { try FileHandle.standardOutput.write(contentsOf: data + Data("\n".utf8)) } catch { exit(0) }
    }

    static func notification(_ method: String, _ params: [String: Any]) {
        emit(["method": method, "params": params, "emittedAtMs": Int64(Date().timeIntervalSince1970 * 1000)])
    }

    static func nodeName() -> String {
        var info = utsname()
        guard uname(&info) == 0 else { return "localhost" }
        return withUnsafeBytes(of: &info.nodename) { raw in
            String(decoding: raw.prefix { $0 != 0 }, as: UTF8.self)
        }
    }

    static func accountNotification() {
        notification("account/updated", ["authMode": authMethod, "planType": NSNull()])
    }

    static func respond(_ method: String, _ id: Any, _ params: Any?) -> [String: Any] {
        guard let handler = handlers[method] else {
            return ["jsonrpc": "2.0", "id": id,
                    "error": ["code": -32601, "message": "method not found: \(method)"] as [String: Any]]
        }
        let result = handler(params)
        // The real server emits account/updated just before answering account/read.
        if method == "account/read" { accountNotification() }
        return ["jsonrpc": "2.0", "id": id, "result": result]
    }

    static func serve(_ message: [String: Any]) {
        let method = message["method"] as? String
        if method == "initialized" {
            // The notifications the real app-server pushes unprompted.
            notification("remoteControl/status/changed", [
                "status": "disabled", "serverName": nodeName(),
                "installationId": NSNull(), "environmentId": NSNull(),
            ])
            accountNotification()
            return
        }
        // A response, or another notification: nothing to answer.
        guard let method, let id = message["id"], !(id is NSNull) else { return }
        debug("request: \(method)")
        trace(method)
        emit(respond(method, id, message["params"]))
    }

    /// `arguments` as the service gives them: `app-server --listen stdio://`.
    static func run(_ arguments: [String]) -> Int32 {
        guard arguments.first == "app-server" else {
            Terminal.err("codex-appserver-shim: only `app-server` is implemented")
            return 2
        }
        debug("started")
        while let line = readLine(strippingNewline: true) {
            let text = line.trimmingCharacters(in: .whitespacesAndNewlines)
            if text.isEmpty { continue }
            guard let message = JSON.object(text) else {
                debug("ignoring unparseable line")
                continue
            }
            serve(message)
        }
        debug("stdin closed, exiting")
        return 0
    }
}
