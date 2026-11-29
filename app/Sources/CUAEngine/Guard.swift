import Foundation

/// Running other programs and waiting for them, with a limit on the wait.
enum Shell {
    struct Result {
        let status: Int32
        let out: String
        let err: String
    }

    enum Launch {
        case finished(Result)
        /// It was still running when the wait ran out, and was told to stop.
        case timedOut
        /// It could not be started at all.
        case failed
    }

    /// Run `arguments[0]` (a full path) and return what it wrote, or nil when it
    /// could not be started or did not finish in time.
    static func run(_ arguments: [String], timeout: TimeInterval = 30, keepError: Bool = false) -> Result? {
        if case .finished(let result) = launch(arguments, timeout: timeout, keepError: keepError) { return result }
        return nil
    }

    /// What a program that starts an app for the user is given of this process's
    /// environment: who the user is and where their files are, and nothing else.
    ///
    /// `/usr/bin/open` hands the app it starts everything it was given itself
    /// (measured, FINDINGS "Swift 引擎"). This process was started by an agent's host
    /// and carries that host's variables, its session tokens among them. With these
    /// alone the app gets what it would from the Dock: LaunchServices adds the rest.
    static func plainEnvironment(from environment: [String: String] = Config.environment) -> [String: String] {
        var plain = ["PATH": "/usr/bin:/bin:/usr/sbin:/sbin"]
        for key in ["HOME", "USER", "LOGNAME", "TMPDIR"] {
            if let value = environment[key], !value.isEmpty { plain[key] = value }
        }
        return plain
    }

    /// The same, saying which of the two it was, and with something to feed it.
    /// `environment` replaces this process's own for the program; nil hands it on.
    static func launch(_ arguments: [String], input: Data? = nil, timeout: TimeInterval = 30,
                       keepError: Bool = false, environment: [String: String]? = nil) -> Launch {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: arguments[0])
        process.arguments = Array(arguments.dropFirst())
        if let environment { process.environment = environment }
        let out = Pipe(), err = Pipe(), feed = Pipe()
        process.standardInput = input == nil ? FileHandle.nullDevice : feed
        process.standardOutput = out
        process.standardError = keepError ? err : FileHandle.nullDevice
        let done = DispatchSemaphore(value: 0)
        process.terminationHandler = { _ in done.signal() }
        do { try process.run() } catch { return .failed }
        if let input {
            DispatchQueue.global().async {
                try? feed.fileHandleForWriting.write(contentsOf: input)
                try? feed.fileHandleForWriting.close()
            }
        }
        // Read while it runs: a full pipe would otherwise hold it up for good.
        var written = Data(), complained = Data()
        let reading = DispatchGroup()
        DispatchQueue.global().async(group: reading) { written = out.fileHandleForReading.readDataToEndOfFile() }
        if keepError {
            DispatchQueue.global().async(group: reading) { complained = err.fileHandleForReading.readDataToEndOfFile() }
        }
        if done.wait(timeout: .now() + timeout) == .timedOut {
            process.terminate()
            if done.wait(timeout: .now() + 2) == .timedOut { kill(process.processIdentifier, SIGKILL) }
            return .timedOut
        }
        reading.wait()
        return .finished(Result(status: process.terminationStatus, out: String(decoding: written, as: UTF8.self),
                                err: String(decoding: complained, as: UTF8.self)))
    }
}

/// Makes the Computer Use service reachable and usable. Three measured facts shape it:
///
/// 1. `SkyComputerUseService` starts `codex app-server --listen stdio://` and finds
///    `codex` on **its own PATH**. With none there the child dies at once and every
///    request that needs it fails with `-10005`; `ping` keeps working, which is why
///    the failure looks like a service that is up.
/// 2. How the service is started decides whether it has its permissions. Started by
///    launchd it is its own responsible process, and Accessibility and Screen
///    Recording belong to `com.openai.sky.CUAService`. Started as a child of some
///    other process, they are that process's, and UI calls are refused.
/// 3. `open --env` and `launchctl setenv` do not carry a PATH into the service. A
///    LaunchAgent's `EnvironmentVariables` does.
///
/// So: a small LaunchAgent, started on demand, gives the service the right identity
/// and the right PATH, and the Codex desktop app is not needed.
enum Guard {
    typealias Log = (String) -> Void

    static let agentLabel = "com.codex-computer-use.bridge"
    /// Labels used before the project dropped "-mcp" from its name: installing or
    /// removing the agent retires these, so an upgrade leaves no second agent.
    static let legacyAgentLabels = ["com.codex-computer-use-mcp.bridge"]

    /// The service's PATH after our own entry. Fixed on purpose: taking the caller's
    /// PATH made the LaunchAgent differ per caller, and every difference rewrote the
    /// plist and restarted the service.
    static let serviceBasePath = "/usr/bin:/bin:/usr/sbin:/sbin"
    /// Whole seconds launchd keeps between two starts of the service. Its default is
    /// 10 and 1 is the floor.
    static let serviceThrottle = 1
    /// How long a started service gets to open its socket before it is replaced. It
    /// normally listens within a third of a second.
    static let startupGrace: TimeInterval = 10

    static let launchctl = "/bin/launchctl"
    static let pgrep = "/usr/bin/pgrep"

    // MARK: the socket

    static func socketConnectable(_ path: String? = nil) -> Bool {
        let path = path ?? Config.socketPath()
        let descriptor = socket(AF_UNIX, SOCK_STREAM, 0)
        guard descriptor >= 0 else { return false }
        defer { close(descriptor) }
        var address = sockaddr_un()
        address.sun_family = sa_family_t(AF_UNIX)
        let bytes = Array(path.utf8)
        let room = MemoryLayout.size(ofValue: address.sun_path)
        guard bytes.count < room else { return false }
        withUnsafeMutableBytes(of: &address.sun_path) { buffer in
            buffer.copyBytes(from: bytes)
        }
        let length = socklen_t(MemoryLayout<sockaddr_un>.size)
        return withUnsafePointer(to: &address) { pointer in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) { connect(descriptor, $0, length) == 0 }
        }
    }

    /// When, after a start was asked for, launchd is asked whether it acted on it
    /// (seconds into the wait). A started service listens within a third of a second,
    /// so a normal start never gets to the first look; the second is for a start
    /// that came to nothing.
    static let startChecks: [TimeInterval] = [0.5, 2.0]

    /// Poll until the socket accepts a connection. Short steps: a started service
    /// listens within a third of a second, and every one-off call waits here.
    ///
    /// `asked` says a start was just asked for. launchd answers a kickstart for a job
    /// it still counts as running by doing nothing, and it counts one as running
    /// until it has taken note of the exit: a call that follows another closely can
    /// land in between. The job is then "not running" with no start scheduled, and
    /// nothing would come up before the grace runs out, so launchd is asked again.
    static func waitForSocket(_ seconds: TimeInterval, asked: Bool = false, _ log: Log? = nil) -> Bool {
        let started = Date()
        var checks = asked ? startChecks : []
        while Date().timeIntervalSince(started) < seconds {
            if socketConnectable() { return true }
            if let next = checks.first, Date().timeIntervalSince(started) >= next {
                checks.removeFirst()
                if shimEntry() != nil, agentState() == "not running" {
                    log?("launchd did not act on the start; asking again")
                    _ = kickstartAgent()
                }
            }
            usleep(50_000)
        }
        return false
    }

    // MARK: the stand-in on the service's PATH

    /// What a generated `codex` wrapper execs. Nil until a command-line engine opts
    /// in (`CommandLineTool.run` sets `[Config.entry]`), so a host process such as
    /// CUA Console that links this library never writes a wrapper pointing at itself,
    /// writes the LaunchAgent or starts the service.
    static var standIn: [String]?

    static let noStandIn = "this process has no codex stand-in, so it will not change the LaunchAgent or start the service"

    /// What the generated `codex` should exec, or nil when this process is not one.
    static func shimEntry() -> [String]? {
        standIn.flatMap { $0.isEmpty ? nil : $0 }
    }

    static func wrapperBody(_ entry: [String]) -> String {
        "#!/bin/bash\n"
            + "# Generated by codex-computer-use: gives SkyComputerUseService a\n"
            + "# `codex` that speaks the app-server protocol it expects. Do not edit.\n"
            + "exec \(entry.map(shellQuoted).joined(separator: " ")) \"$@\"\n"
    }

    /// The folder holding an executable `codex` for the service's PATH. The wrapper
    /// is generated beside the state, so the project ships no launcher of its own.
    /// With no stand-in set, nothing is written: an existing wrapper is reported as
    /// is so read-only checks (`agentInstalled`) still see the real engine's agent.
    static func shimDir(_ log: Log? = nil) -> String? {
        if let override = Config.given(Config.environment["CUA_SHIM_DIR"]), Config.isFile(override + "/codex") {
            return override
        }
        let folder = Config.join(Config.stateDir(), "bin")
        let path = folder + "/codex"
        guard let entry = shimEntry() else {
            return Config.isFile(path) ? folder : nil
        }
        let body = wrapperBody(entry)
        // Touched only when it changed.
        if Files.text(path) == body { return folder }
        do {
            try FileManager.default.createDirectory(atPath: folder, withIntermediateDirectories: true)
            try body.write(toFile: path, atomically: false, encoding: .utf8)
            try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: path)
            log?("generated \(path)")
            return folder
        } catch {
            log?("could not generate a codex wrapper: \(error.localizedDescription)")
            return nil
        }
    }

    // MARK: who is running

    static func domain() -> String { "gui/\(getuid())" }
    static func agentTarget() -> String { domain() + "/" + agentLabel }

    /// True when the Codex desktop app shows up in the user's launchd domain.
    static func codexAppRunning() -> Bool {
        let names = Shell.run([launchctl, "print", domain()], timeout: 20)?.out ?? ""
        if names.contains("application.\(Config.codexBundleID).") || names.contains("\t\(Config.codexBundleID)") {
            return true
        }
        guard let app = Config.codexApp() else { return false }
        return Shell.run([pgrep, "-f", processPattern(app + "/Contents/MacOS")], timeout: 10)?.status == 0
    }

    static func servicePids() -> [Int32] {
        let asked = processPattern("Codex Computer Use.app/Contents/MacOS/SkyComputerUseService")
        let found = Shell.run([pgrep, "-f", asked], timeout: 10)?.out ?? ""
        return found.split(whereSeparator: \.isWhitespace).compactMap { Int32($0) }
    }

    /// `text` as a pattern for `pgrep -f` that finds a command line holding it and no other.
    /// Every character stands for itself, and the first sits in brackets: a `pgrep` asked the
    /// same thing by another process at the same moment has this pattern in its own
    /// arguments, and must not be taken for what is looked for. It was: two status reports
    /// side by side each saw the Codex app running, and a service where there was none.
    static func processPattern(_ text: String) -> String {
        var pattern = ""
        for (index, character) in text.enumerated() {
            if index == 0, !"^]\\".contains(character) {
                pattern += "[\(character)]"
            } else if "\\.[]{}()*+?^$|".contains(character) {
                pattern += "\\\(character)"
            } else {
                pattern.append(character)
            }
        }
        return pattern
    }

    static func serviceBinary() -> String { Config.cuaServiceApp() + "/Contents/MacOS/SkyComputerUseService" }

    /// What the service needs from us: a `codex` on PATH, and CODEX_HOME.
    static func serviceEnvironment() -> [String: String] {
        var env = Config.environment
        env["PATH"] = shimDir().map { $0 + ":" + serviceBasePath } ?? serviceBasePath
        if (env["CODEX_HOME"] ?? "").isEmpty { env["CODEX_HOME"] = Config.codexHome }
        return env
    }

    // MARK: the LaunchAgent

    static func agentPlistPath(_ label: String = agentLabel) -> String {
        Config.home + "/Library/LaunchAgents/" + label + ".plist"
    }

    /// What the service (and the stand-in it starts) may need from the caller.
    static let forwardedEnvironment = ["PATH", "CODEX_HOME", "CUA_SHIM_DEBUG", "CUA_MCP_STATE_DIR"]

    static func agentPlist() -> [String: Any] {
        let env = serviceEnvironment()
        var forwarded: [String: String] = [:]
        for key in forwardedEnvironment {
            if let value = env[key], !value.isEmpty { forwarded[key] = value }
        }
        return [
            "Label": agentLabel,
            "ProgramArguments": [serviceBinary()],
            "EnvironmentVariables": forwarded,
            "RunAtLoad": false,
            "KeepAlive": false,
            "ProcessType": "Interactive",
            // The service exits with its last client, so every one-off call starts it
            // again. With launchd's default of 10 seconds between starts, `kickstart`
            // blocks for the rest of that window.
            "ThrottleInterval": serviceThrottle,
        ]
    }

    /// The plist as text, spelled the way Python's `plistlib` spells it, so that the
    /// two engines agree byte for byte on a file they both keep up to date: a
    /// different spelling of the same agent would have each of them rewrite it, and
    /// reload the service, after the other.
    static func agentPlistText() -> String { plistText(agentPlist()) }

    static func plistText(_ plist: [String: Any]) -> String {
        func escaped(_ text: String) -> String {
            text.replacingOccurrences(of: "&", with: "&amp;").replacingOccurrences(of: "<", with: "&lt;")
                .replacingOccurrences(of: ">", with: "&gt;")
        }
        func write(_ value: Any, _ depth: Int) -> String {
            let pad = String(repeating: "\t", count: depth)
            switch JSON.kind(value) {
            case .bool(let flag): return pad + (flag ? "<true/>" : "<false/>") + "\n"
            case .int(let number): return pad + "<integer>\(number)</integer>\n"
            case .string(let text): return pad + "<string>\(escaped(text))</string>\n"
            case .array(let list):
                return pad + "<array>\n" + list.map { write($0, depth + 1) }.joined() + pad + "</array>\n"
            case .object(let object):
                if object.isEmpty { return pad + "<dict/>\n" }
                return pad + "<dict>\n" + object.keys.sorted().map {
                    pad + "\t<key>\(escaped($0))</key>\n" + write(object[$0]!, depth + 1)
                }.joined() + pad + "</dict>\n"
            default: return ""
            }
        }
        return "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n"
            + "<!DOCTYPE plist PUBLIC \"-//Apple//DTD PLIST 1.0//EN\" "
            + "\"http://www.apple.com/DTDs/PropertyList-1.0.dtd\">\n"
            + "<plist version=\"1.0\">\n" + write(plist, 0) + "</plist>\n"
    }

    /// Whether the plist on disk describes the agent we want, however it is spelled.
    static func agentInstalled() -> Bool {
        guard let data = Files.read(agentPlistPath()),
              let held = try? PropertyListSerialization.propertyList(from: data, format: nil) as? NSDictionary
        else { return false }
        return held.isEqual(to: agentPlist())
    }

    static func agentLoaded() -> Bool {
        Shell.run([launchctl, "print", agentTarget()], timeout: 15)?.status == 0
    }

    /// launchd's word for the service job ("running", "not running", "spawn
    /// scheduled", …), or nil when the agent is not loaded or launchd does not say.
    static func agentState() -> String? {
        guard let printed = Shell.run([launchctl, "print", agentTarget()], timeout: 15), printed.status == 0 else {
            return nil
        }
        return state(in: printed.out)
    }

    static func state(in printed: String) -> String? {
        let mark = "\tstate = "
        return printed.components(separatedBy: "\n").first { $0.hasPrefix(mark) }
            .map { $0.dropFirst(mark.count).trimmingCharacters(in: .whitespaces) }
    }

    /// nil when a launchctl call succeeded, else why it did not.
    private static func launchctlFailure(_ verb: String, _ arguments: [String]) -> String? {
        let result = Shell.run([launchctl] + arguments, timeout: 30, keepError: true)
        if result?.status == 0 { return nil }
        let detail = result?.err.trimmingCharacters(in: .whitespacesAndNewlines) ?? "launchctl failed"
        return "launchctl \(verb) failed: \(detail)"
    }

    /// Write the LaunchAgent plist and (re)load it if anything changed.
    static func installAgent(_ log: Log? = nil) -> (Bool, String) {
        guard shimEntry() != nil else { return (false, noStandIn) }
        retireLegacyAgents(log)
        let path = agentPlistPath()
        let changed = !agentInstalled()
        if changed {
            do {
                try FileManager.default.createDirectory(
                    atPath: (path as NSString).deletingLastPathComponent, withIntermediateDirectories: true)
                try agentPlistText().write(toFile: path, atomically: false, encoding: .utf8)
                log?("installed LaunchAgent \(path)")
            } catch {
                return (false, "cannot write \(path): \(error.localizedDescription)")
            }
        }
        if changed || !agentLoaded() {
            _ = Shell.run([launchctl, "bootout", agentTarget()], timeout: 30)
            if let failure = launchctlFailure("bootstrap", ["bootstrap", domain(), path]) { return (false, failure) }
        }
        return (true, path)
    }

    private static func retireLegacyAgents(_ log: Log?) {
        for label in legacyAgentLabels {
            let path = agentPlistPath(label)
            guard Config.isFile(path) else { continue }
            _ = Shell.run([launchctl, "bootout", domain() + "/" + label], timeout: 30)
            do {
                try FileManager.default.removeItem(atPath: path)
                log?("retired legacy LaunchAgent \(label)")
            } catch {
                log?("could not remove legacy LaunchAgent \(path): \(error.localizedDescription)")
            }
        }
    }

    /// Start the service through launchd; `kill` replaces an instance that is running.
    ///
    /// Plain `kickstart` is the default on purpose. launchd defers a start that comes
    /// within the throttle interval of the previous one, and `-k` then kills the very
    /// instance that deferred start produced, which defers the next one all over
    /// again: every back-to-back call paid the throttle twice.
    static func kickstartAgent(kill: Bool = false) -> (Bool, String) {
        guard shimEntry() != nil else { return (false, noStandIn) }
        let arguments = (kill ? ["kickstart", "-k"] : ["kickstart"]) + [agentTarget()]
        if let failure = launchctlFailure("kickstart", arguments) { return (false, failure) }
        return (true, "kickstarted")
    }

    // MARK: the service

    static func noRuntimeHint() -> String { fetchVendorHint() }

    /// Start the service through launchd so it keeps its own TCC identity. There is
    /// no other way in: started as our child it would have our permissions, not its
    /// own, and every UI call would be refused.
    static func startService(_ log: Log? = nil) -> (Bool, String) {
        guard shimEntry() != nil else { return (false, noStandIn) }
        let binary = serviceBinary()
        guard Config.isFile(binary) else {
            return (false, "service binary not found at \(binary)\n  \(noRuntimeHint())")
        }
        log?("app-server: bundled stand-in (\(shimDir(log) ?? "(unavailable)")/codex)")
        var (ok, detail) = installAgent(log)
        if ok {
            (ok, detail) = kickstartAgent()
            if ok { return (true, "launched via LaunchAgent \(agentLabel)") }
        }
        return (false, detail)
    }

    /// Terminate every Computer Use service instance.
    @discardableResult
    static func stopService(_ log: Log? = nil) -> Bool {
        let pids = servicePids()
        guard !pids.isEmpty else { return false }
        log?("stopping Computer Use service (pids: \(pids.map(String.init).joined(separator: ", ")))")
        pids.forEach { _ = kill($0, SIGTERM) }
        let deadline = Date().addingTimeInterval(6)
        while Date() < deadline, !servicePids().isEmpty { usleep(300_000) }
        servicePids().forEach { _ = kill($0, SIGKILL) }
        usleep(500_000)
        return true
    }

    /// Make sure something is listening on computeruse.sock.
    static func ensureSocket(_ log: Log? = nil, wait: TimeInterval = 45) -> (Bool, String) {
        guard shimEntry() != nil else { return (false, noStandIn) }
        if socketConnectable() { return (true, "socket already reachable") }
        let (ok, detail) = startService(log)
        guard ok else { return (false, detail) }
        let grace = min(wait, startupGrace)
        if waitForSocket(grace, asked: true, log) { return (true, detail) }
        if wait > grace {
            // Running but deaf, which a plain kickstart leaves alone: replace it.
            log?("the service has not opened its socket after \(Int(grace))s; restarting it")
            _ = kickstartAgent(kill: true)
            if waitForSocket(wait - grace) { return (true, detail) }
        }
        return (false, "socket \(Config.socketPath()) did not accept a connection within \(Int(wait))s.\n"
            + "  - Is the runtime installed? \(Config.cuaServiceApp())\n"
            + "  - Service output: \(Config.join(Config.stateDir(), "service.log"))")
    }

    /// Stop the service and bring it back through launchd. The Codex desktop app is
    /// left alone: if it owns the service, a running Codex session depends on it.
    static func restartService(_ log: Log? = nil, wait: TimeInterval = 40) -> (Bool, String) {
        guard shimEntry() != nil else { return (false, noStandIn) }
        if codexAppRunning() {
            return (false, "the Codex desktop app is running and owns the Computer Use service; "
                + "refusing to restart it")
        }
        stopService(log)
        return ensureSocket(log, wait: wait)
    }

    // MARK: checks

    /// Every prerequisite, by name. Throws `.fatal` with the remedy when one is missing.
    static func preflight(_ log: Log? = nil, wait: TimeInterval = 45) throws -> [String: String] {
        guard shimEntry() != nil else { throw EngineError.fatal("codex-computer-use: \(noStandIn)") }
        let (command, _) = Config.nodeReplCommand()
        guard let nodeRepl = command, Config.isFile(nodeRepl) else {
            throw EngineError.fatal(runtimeMissing())
        }
        let (ok, detail) = ensureSocket(log, wait: wait)
        guard ok else { throw EngineError.fatal("codex-computer-use: \(detail)") }
        return [
            "node_repl": nodeRepl,
            "service": detail,
            "socket": Config.socketPath(),
            "service_pids": "[" + servicePids().map(String.init).joined(separator: ", ") + "]",
            "appserver_shim": shimDir() ?? "(unavailable)",
            "vendor": Config.vendorDir() ?? "(none)",
            "codex_app": Config.codexApp() ?? "(not found)",
            "codex_app_running": codexAppRunning() ? "True" : "False",
            "launch_agent": agentInstalled() ? agentPlistPath() : "(not installed)",
            "cua_app": Config.cuaServiceApp(),
        ]
    }
}
