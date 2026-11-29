import Foundation

/// What went wrong, in the three kinds the callers tell apart.
public enum EngineError: Error, CustomStringConvertible {
    /// The app or site must not be driven: a policy decision, not a fault.
    case denied(String)
    /// Something failed on the way to the service or in it.
    case runtime(String)
    /// The configuration cannot be used at all; the process says why and stops.
    case fatal(String)

    public var message: String {
        switch self {
        case .denied(let text), .runtime(let text), .fatal(let text): return text
        }
    }

    public var description: String { message }
}

/// Where everything is, and the few constants the rest goes by.
public enum Config {
    /// Version of this project.
    public static let version = "1.0.0"
    /// The protocol the service speaks. Written here and nowhere else in this engine;
    /// `NodeRepl` puts it into bridge.js.
    public static let apiVersion = "CodexComputerUseIPC-5"

    static let cuaGroup = "2DC432GLL2.com.openai.sky.CUAService"
    static let cuaBundleID = "com.openai.sky.CUAService"
    static let codexBundleID = "com.openai.codex"
    /// The app a person edits the policy and the approvals in. Computer Use never
    /// drives it, whatever the policy says: an agent that could click through it
    /// would grant itself anything.
    static let consoleBundleID = "com.codex-computer-use.console"

    static let vendorServiceSubpath = "Codex Computer Use.app"

    static var environment: [String: String] { ProcessInfo.processInfo.environment }

    /// The user's folder, the way `os.path.expanduser("~")` finds it: `$HOME` first.
    /// Both engines must land on the same paths, also for a caller that moved HOME.
    static var home: String { given(environment["HOME"]) ?? NSHomeDirectory() }

    /// `os.path.join` for one more component: no second slash after a folder that
    /// ends in one. The two engines write the same paths into the LaunchAgent, and
    /// a different spelling would have each rewrite it after the other.
    static func join(_ folder: String, _ name: String) -> String {
        folder.isEmpty || folder.hasSuffix("/") ? folder + name : folder + "/" + name
    }

    /// `~` and `~/…` as the user's folder; anything else as it is, not normalised.
    static func expandUser(_ path: String) -> String {
        if path == "~" { return home }
        return path.hasPrefix("~/") ? home + path.dropFirst(1) : path
    }

    /// The one folder per user everything is kept in: the policy, approvals, audit
    /// log, screenshots and logs at its top, the runtime under vendor/.
    static var homeDir: String { home + "/.codex-computer-use" }

    /// The runtime: the only place it is looked for.
    static var vendorHomeTree: String { homeDir + "/vendor/macos" }

    static func given(_ value: String?) -> String? {
        guard let text = value?.trimmingCharacters(in: .whitespacesAndNewlines), !text.isEmpty else { return nil }
        return text
    }

    static var codexHome: String { given(environment["CODEX_HOME"]) ?? home + "/.codex" }

    /// The program people and hosts run: this executable.
    public static var entry: String {
        Bundle.main.executableURL?.resolvingSymlinksInPath().path ?? CommandLine.arguments[0]
    }

    // MARK: the runtime

    static func isDirectory(_ path: String) -> Bool {
        var directory: ObjCBool = false
        return FileManager.default.fileExists(atPath: path, isDirectory: &directory) && directory.boolValue
    }

    static func isFile(_ path: String) -> Bool {
        var directory: ObjCBool = false
        return FileManager.default.fileExists(atPath: path, isDirectory: &directory) && !directory.boolValue
    }

    /// The runtime tree, or nil while there is no complete one.
    static func vendorDir() -> String? {
        Vendor.isCompleteTree(vendorHomeTree) ? vendorHomeTree : nil
    }

    /// What exists in the runtime folder and what is missing.
    static func vendorReport() -> [[String: Any]] {
        let path = vendorHomeTree
        let service = isDirectory(path + "/" + vendorServiceSubpath)
        let repl = isFile(path + "/bin/node_repl"), node = isFile(path + "/bin/node")
        return [["path": path, "service": service, "node_repl": repl, "node": node,
                 "usable": Vendor.isCompleteTree(path)]]
    }

    static func vendoredBin(_ name: String) -> String? {
        guard let root = vendorDir() else { return nil }
        let path = root + "/bin/" + name
        return isFile(path) ? path : nil
    }

    static func socketPath() -> String {
        if let override = given(environment["SKY_CUA_SERVICE_NATIVE_PIPE_PATH"]) { return override }
        return home + "/Library/Group Containers/" + cuaGroup + "/IPC/computeruse.sock"
    }

    /// `Codex Computer Use.app` in the runtime folder, whether or not it is there
    /// yet: the path also goes into messages.
    static func cuaServiceApp() -> String { vendorHomeTree + "/" + vendorServiceSubpath }

    /// (the signed node_repl in the runtime folder, or nil; the environment it needs)
    static func nodeReplCommand() -> (String?, [String: String]) {
        let command = vendoredBin("node_repl")
        var env: [String: String] = [:]
        if command != nil, let node = vendoredBin("node") { env["NODE_REPL_NODE_PATH"] = node }
        env["CODEX_HOME"] = codexHome
        return (command, env)
    }

    // MARK: the Codex desktop app (only to leave its service alone)

    static func codexAppCandidates() -> [String] {
        var out: [String] = []
        if let override = given(environment["CODEX_APP_PATH"]) { out.append(override) }
        out += ["/Applications/ChatGPT.app", "/Applications/Codex.app", home + "/Applications/ChatGPT.app"]
        let installed = (try? FileManager.default.contentsOfDirectory(atPath: "/Applications")) ?? []
        out += installed.filter { $0.hasSuffix(".app") }.sorted().map { "/Applications/" + $0 }
        return out
    }

    static func bundleInfo(_ app: String) -> [String: Any] {
        guard let data = FileManager.default.contents(atPath: app + "/Contents/Info.plist"),
              let info = try? PropertyListSerialization.propertyList(from: data, format: nil) as? [String: Any]
        else { return [:] }
        return info
    }

    /// The Codex desktop app (bundle id com.openai.codex), or nil.
    static func codexApp() -> String? {
        codexAppCandidates().first { bundleInfo($0)["CFBundleIdentifier"] as? String == codexBundleID }
    }

    // MARK: local state

    /// Where the policy, the approvals and the logs are. Made when it is missing.
    public static func stateDir() -> String {
        let files = FileManager.default
        if let override = given(environment["CUA_MCP_STATE_DIR"]) {
            let path = expandUser(override)
            try? files.createDirectory(atPath: path, withIntermediateDirectories: true)
            return path
        }
        let candidates = [homeDir, home + "/.cache/codex-computer-use",
                          join(NSTemporaryDirectory(), "codex-computer-use")]
        for path in candidates where (try? files.createDirectory(
            atPath: path, withIntermediateDirectories: true)) != nil {
            return path
        }
        return candidates[candidates.count - 1]
    }

    static func policyPath() -> String {
        if let path = environment["CUA_MCP_POLICY"], !path.isEmpty { return path }
        return join(stateDir(), "policy.json")
    }

    static func approvalsPath() -> String { join(stateDir(), "approvals.json") }
}

/// Small things about files and time that several parts need.
enum Files {
    static func read(_ path: String) -> Data? { FileManager.default.contents(atPath: path) }

    static func text(_ path: String) -> String? { read(path).flatMap { String(data: $0, encoding: .utf8) } }

    static func size(_ path: String) -> Int {
        ((try? FileManager.default.attributesOfItem(atPath: path))?[.size] as? NSNumber)?.intValue ?? -1
    }

    /// Move a file that has outgrown `limit` bytes to `<path>.1`. A failure leaves it
    /// growing, which beats losing the record about to be written.
    static func rollOver(_ path: String, limit: Int) {
        guard size(path) > limit else { return }
        _ = rename(path, path + ".1")
    }

    /// Append in one write to a file opened for appending, as Python's `open(path, "a")`
    /// does: several processes add to the audit log and the stand-in's trace at once,
    /// and seeking to the end first lets one line land on another.
    static func append(_ text: String, to path: String) -> Bool {
        let descriptor = open(path, O_WRONLY | O_APPEND | O_CREAT, 0o644)
        guard descriptor >= 0 else { return false }
        defer { close(descriptor) }
        let bytes = Array(text.utf8)
        return bytes.withUnsafeBytes { write(descriptor, $0.baseAddress, $0.count) } == bytes.count
    }

    static func stamp(_ format: String, utc: Bool = false, at date: Date = Date()) -> String {
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.dateFormat = format
        if utc { formatter.timeZone = TimeZone(identifier: "UTC") }
        return formatter.string(from: date)
    }
}

/// How a shell would have to be given `text` for it to arrive whole: what Python's
/// `shlex.quote` writes, which is what the wrapper script and the hints use.
func shellQuoted(_ text: String) -> String {
    let safe = CharacterSet(charactersIn: "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789@%+=:,./-_")
    if !text.isEmpty, text.unicodeScalars.allSatisfy(safe.contains) { return text }
    return "'" + text.replacingOccurrences(of: "'", with: "'\"'\"'") + "'"
}
