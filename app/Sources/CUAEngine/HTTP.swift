import Foundation
import Security

/// MCP over Streamable HTTP (protocol 2025-06-18), on `127.0.0.1` unless the user
/// names another address of this Mac: the bearer token, the LaunchAgent, the status
/// report, the refusal throttle, and the pure request validator shared by the
/// listener and `--debug-dump http-decide`.
public enum HTTP {
    public static let defaultPort = 47318
    public static let portRange = 1024...65535
    public static let agentLabel = "com.codex-computer-use.http"
    /// Where the listener is unless told otherwise: this Mac only.
    public static let defaultBind = "127.0.0.1"
    /// Every IPv4 address this Mac has.
    public static let anyBind = "0.0.0.0"
    /// A token being written, until it is renamed over the token file.
    static let newSuffix = ".new"
    /// A token the user chose is this long at least and at most; the one made here is 64.
    public static let tokenLengths = 16...256

    static let tokenName = "http-token"
    static let logName = "http.log"
    static let logMaxBytes = 256 * 1024
    static let defaultIdle = 600
    static let agentThrottle = 10
    static let forwardedEnvironment = ["CODEX_HOME", "CUA_MCP_POLICY", "CUA_MCP_STATE_DIR"]

    static let maxHeadBytes = 16_384
    static let maxHeaderLines = 64
    static let maxMethodLength = 16
    static let maxTargetLength = 2_048
    static let maxBodyBytes = 8_388_608
    static let maxOpenConnections = 16
    static let maxWaitingRequests = 8
    static let requestTimeout: TimeInterval = 10
    /// How long a write may make no progress before the connection is given up on: a
    /// client that never reads its answer must not keep one of the 16 places for good.
    static let answerTimeout = 30
    static let errorDrainSeconds: TimeInterval = 1
    static let errorDrainMaxBytes = 65_536
    static let refusalWindow: TimeInterval = 600

    static let parseErrorBody = #"{"jsonrpc":"2.0","id":null,"error":{"code":-32700,"message":"Parse error"}}"#
    static let invalidRequestBody = #"{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Invalid Request"}}"#

    /// Test seams: never touched in production, replaced in `--selftest` so tests
    /// neither call `/bin/launchctl` nor need a second Unix user.
    static var runLaunchctl: ([String]) -> Shell.Result? = { arguments in
        Shell.run([Guard.launchctl] + arguments, timeout: 30, keepError: true)
    }
    static var currentUID: () -> uid_t = { getuid() }
    /// How a wait is spent: asleep, except in `--selftest`.
    static var pause: (TimeInterval) -> Void = { Thread.sleep(forTimeInterval: $0) }

    // MARK: ports, paths and idle

    /// Parse a plain decimal port in `1024...65535`.
    static func parsePort(_ raw: String) -> Int? {
        guard !raw.isEmpty, raw.unicodeScalars.allSatisfy({ ("0"..."9").contains($0) }),
              let port = Int(raw), portRange.contains(port) else { return nil }
        return port
    }

    /// Resolve `--port`, else `CUA_HTTP_PORT`, else what `installed` holds (the port
    /// the LaunchAgent was last given), else 47318. Returns `(nil, problem)` for a
    /// usage error (exit 2).
    static func resolvePort(_ explicit: String?, installed: Int? = nil,
                            environment: [String: String] = Config.environment) -> (Int?, String?) {
        if let explicit {
            guard let port = parsePort(explicit) else {
                return (nil, "--port must be a number in 1024...65535")
            }
            return (port, nil)
        }
        if let raw = Config.given(environment["CUA_HTTP_PORT"]) {
            guard let port = parsePort(raw) else {
                return (nil, "CUA_HTTP_PORT must be a number in 1024...65535")
            }
            return (port, nil)
        }
        return (installed.flatMap { portRange.contains($0) ? $0 : nil } ?? defaultPort, nil)
    }

    /// Seconds of engine inactivity before releasing the bridge and browser client;
    /// 0 means never.
    static func idleSeconds(_ environment: [String: String] = Config.environment) -> Int {
        let raw = (environment["CUA_HTTP_IDLE"] ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        guard !raw.isEmpty, let seconds = Double(raw), seconds.isFinite else { return defaultIdle }
        return Int(min(max(seconds, 0), Daemon.longestIdle))
    }

    /// The state folder path without creating any directory on disk, for read-only
    /// status reports and dumps.
    static func stateDirForRead(_ environment: [String: String] = Config.environment) -> String {
        if let override = Config.given(environment["CUA_MCP_STATE_DIR"]) {
            return Config.expandUser(override)
        }
        let home = Config.given(environment["HOME"]) ?? Config.home
        let homeDir = home + "/.codex-computer-use"
        let candidates = [homeDir, home + "/.cache/codex-computer-use",
                          Config.join(NSTemporaryDirectory(), "codex-computer-use")]
        return candidates.first(where: Config.isDirectory) ?? homeDir
    }

    /// An IPv4 address as four plain decimal numbers, or nil: no name, no IPv6, no
    /// leading zero, nothing a resolver would have to be asked about.
    public static func parseBind(_ raw: String) -> String? {
        let parts = raw.split(separator: ".", omittingEmptySubsequences: false)
        guard parts.count == 4 else { return nil }
        for part in parts {
            guard (1...3).contains(part.utf8.count), part.utf8.allSatisfy({ (0x30...0x39).contains($0) }),
                  part == "0" || part.utf8.first != 0x30, let number = Int(part), number <= 255 else { return nil }
        }
        return raw
    }

    /// `--bind`, else `CUA_HTTP_BIND`, else what `installed` holds (the address the
    /// LaunchAgent was last given), else 127.0.0.1. `(nil, problem)` is a usage error.
    static func resolveBind(_ explicit: String?, installed: String? = nil,
                            environment: [String: String] = Config.environment) -> (String?, String?) {
        if let explicit {
            guard let bind = parseBind(explicit) else {
                return (nil, "--bind must be an IPv4 address of this Mac, such as 127.0.0.1, or 0.0.0.0 for all of them")
            }
            return (bind, nil)
        }
        if let raw = Config.given(environment["CUA_HTTP_BIND"]) {
            guard let bind = parseBind(raw) else {
                return (nil, "CUA_HTTP_BIND must be an IPv4 address of this Mac, such as 127.0.0.1, or 0.0.0.0 for all of them")
            }
            return (bind, nil)
        }
        return (installed.flatMap(parseBind) ?? defaultBind, nil)
    }

    /// True for an address only this Mac can reach.
    public static func isLoopback(_ bind: String) -> Bool { bind.hasPrefix("127.") }

    /// The address a client on this Mac is given. A listener on every address has no
    /// one address of its own; from here it is reached at 127.0.0.1.
    static func url(bind: String = defaultBind, port: Int) -> String {
        "http://\(bind == anyBind ? defaultBind : bind):\(port)/mcp"
    }
    static func tokenPath(in stateDir: String? = nil) -> String {
        Config.join(stateDir ?? Config.stateDir(), tokenName)
    }
    static func logPath(in stateDir: String? = nil) -> String {
        Config.join(stateDir ?? Config.stateDir(), logName)
    }
    static func agentPlistPath() -> String { Guard.agentPlistPath(agentLabel) }
    static func agentTarget() -> String { Guard.domain() + "/" + agentLabel }

    // MARK: the token

    static func isLowerHex(_ byte: UInt8) -> Bool {
        (0x30...0x39).contains(byte) || (0x61...0x66).contains(byte)
    }

    /// What a token is made of: the characters RFC 6750 gives a bearer token.
    static func isTokenByte(_ byte: UInt8) -> Bool {
        switch byte {
        case 0x30...0x39, 0x41...0x5A, 0x61...0x7A: return true
        case 0x2D, 0x2E, 0x5F, 0x7E, 0x2B, 0x2F: return true    // - . _ ~ + /
        default: return false
        }
    }

    /// nil when `bytes` can be the token, else what is wrong with them, in words that
    /// never repeat them. The one made here (64 hex digits) passes; so does anything
    /// of the user's own that is long enough and can travel in an `Authorization` header.
    public static func tokenProblem(_ bytes: [UInt8]) -> String? {
        guard tokenLengths.contains(bytes.count) else {
            return "the token must be \(tokenLengths.lowerBound) to \(tokenLengths.upperBound) characters long"
        }
        let padding = bytes.reversed().prefix { $0 == 0x3D }.count
        guard padding < bytes.count, bytes.dropLast(padding).allSatisfy(isTokenByte) else {
            return "the token may hold letters, digits and - . _ ~ + / only (and = at its end)"
        }
        return nil
    }

    /// Comparison over every byte of the server's token, in a time that depends on
    /// that token's length alone.
    static func tokenMatches(_ candidate: ArraySlice<UInt8>, _ expected: [UInt8]) -> Bool {
        guard tokenLengths.contains(expected.count) else { return false }
        var diff: UInt8 = candidate.count == expected.count ? 0 : 1
        for index in 0..<expected.count {
            let got = index < candidate.count ? candidate[candidate.startIndex + index] : 0
            diff |= got ^ expected[index]
        }
        return diff == 0
    }

    /// 32 bytes from `SecRandomCopyBytes`, as 64 lowercase hex digits.
    static func randomToken() -> [UInt8]? {
        var random = [UInt8](repeating: 0, count: 32)
        let generated = random.withUnsafeMutableBytes { buffer in
            SecRandomCopyBytes(kSecRandomDefault, 32, buffer.baseAddress!)
        }
        guard generated == errSecSuccess else { return nil }
        return Array(random.map { String(format: "%02x", $0) }.joined().utf8)
    }

    /// Read `<state>/http-token` when present, or create it with `0600` and 32 random
    /// bytes from `SecRandomCopyBytes`. Throws `.fatal` naming the path and the fault
    /// (never any content) if an existing file breaks any rule.
    static func loadOrCreateToken(in stateFolder: String? = nil) throws -> [UInt8] {
        let folder = stateFolder ?? Config.stateDir()
        let path = Config.join(folder, tokenName)
        var linkInfo = stat()
        if lstat(path, &linkInfo) != 0 {
            guard errno == ENOENT else {
                throw EngineError.fatal("codex-computer-use: cannot inspect token file \(path): "
                    + String(cString: strerror(errno)))
            }
            try FileManager.default.createDirectory(atPath: folder, withIntermediateDirectories: true)
            guard let random = randomToken() else {
                throw EngineError.fatal("codex-computer-use: cannot generate random token for \(path)")
            }
            let bytes = random + [0x0A]
            let previousMask = umask(0o177)
            let fd = open(path, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0o600)
            umask(previousMask)
            if fd < 0 {
                if errno != EEXIST {
                    throw EngineError.fatal("codex-computer-use: cannot create token file \(path): "
                        + String(cString: strerror(errno)))
                }
            } else {
                _ = fchmod(fd, 0o600)
                var written = 0
                while written < bytes.count {
                    let count = bytes.withUnsafeBytes { write(fd, $0.baseAddress! + written, bytes.count - written) }
                    if count < 0 {
                        if errno == EINTR { continue }
                        let reason = String(cString: strerror(errno))
                        Darwin.close(fd)
                        unlink(path)
                        throw EngineError.fatal("codex-computer-use: cannot write token file \(path): \(reason)")
                    }
                    written += count
                }
                Darwin.close(fd)
            }
        }
        return try readExistingToken(at: path)
    }

    /// Validate and read an existing token file without following symlinks or leaking
    /// its bytes in any error message.
    static func readExistingToken(at path: String) throws -> [UInt8] {
        var linkInfo = stat()
        guard lstat(path, &linkInfo) == 0 else {
            throw EngineError.fatal("codex-computer-use: cannot inspect token file \(path): "
                + String(cString: strerror(errno)))
        }
        if (linkInfo.st_mode & S_IFMT) == S_IFLNK {
            throw EngineError.fatal("codex-computer-use: token file \(path) must be a regular file, not a symbolic link")
        }
        guard (linkInfo.st_mode & S_IFMT) == S_IFREG else {
            throw EngineError.fatal("codex-computer-use: token file \(path) must be a regular file")
        }
        let fd = open(path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        guard fd >= 0 else {
            if errno == ELOOP {
                throw EngineError.fatal("codex-computer-use: token file \(path) must be a regular file, not a symbolic link")
            }
            throw EngineError.fatal("codex-computer-use: cannot open token file \(path): "
                + String(cString: strerror(errno)))
        }
        defer { Darwin.close(fd) }
        var fileInfo = stat()
        guard fstat(fd, &fileInfo) == 0 else {
            throw EngineError.fatal("codex-computer-use: cannot inspect token file \(path): "
                + String(cString: strerror(errno)))
        }
        guard (fileInfo.st_mode & S_IFMT) == S_IFREG else {
            throw EngineError.fatal("codex-computer-use: token file \(path) must be a regular file")
        }
        guard fileInfo.st_uid == currentUID() else {
            throw EngineError.fatal("codex-computer-use: token file \(path) is not owned by the current user")
        }
        guard (fileInfo.st_mode & 0o077) == 0 else {
            throw EngineError.fatal("codex-computer-use: token file \(path) must not grant permissions to group or others")
        }
        var buffer = [UInt8](repeating: 0, count: tokenLengths.upperBound + 2)
        var total = 0
        while total < buffer.count {
            let got = buffer.withUnsafeMutableBytes { read(fd, $0.baseAddress! + total, $0.count - total) }
            if got < 0 {
                if errno == EINTR { continue }
                throw EngineError.fatal("codex-computer-use: cannot read token file \(path): "
                    + String(cString: strerror(errno)))
            }
            if got == 0 { break }
            total += got
        }
        // One line, with or without its newline.
        let held = Array(buffer[0..<(total > 0 && buffer[total - 1] == 0x0A ? total - 1 : total)])
        guard tokenProblem(held) == nil else {
            throw EngineError.fatal("codex-computer-use: token file \(path) must hold one line of "
                + "\(tokenLengths.lowerBound) to \(tokenLengths.upperBound) letters, digits and - . _ ~ + / (= at its end)")
        }
        return held
    }

    /// Put `token` where `folder` keeps it, in one step: a new `0600` file, renamed
    /// over whatever was there. Nothing of the token is in what this throws.
    @discardableResult
    static func storeToken(_ token: [UInt8], in folder: String) throws -> String {
        let path = Config.join(folder, tokenName)
        if let problem = tokenProblem(token) { throw EngineError.fatal("codex-computer-use: \(problem)") }
        try FileManager.default.createDirectory(atPath: folder, withIntermediateDirectories: true)
        let fresh = path + newSuffix
        unlink(fresh)
        let previousMask = umask(0o177)
        let fd = open(fresh, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0o600)
        umask(previousMask)
        guard fd >= 0 else {
            throw EngineError.fatal("codex-computer-use: cannot create token file \(fresh): "
                + String(cString: strerror(errno)))
        }
        _ = fchmod(fd, 0o600)
        let bytes = token + [0x0A]
        var written = 0
        while written < bytes.count {
            let count = bytes.withUnsafeBytes { write(fd, $0.baseAddress! + written, bytes.count - written) }
            if count < 0 {
                if errno == EINTR { continue }
                let reason = String(cString: strerror(errno))
                Darwin.close(fd)
                unlink(fresh)
                throw EngineError.fatal("codex-computer-use: cannot write token file \(fresh): \(reason)")
            }
            written += count
        }
        _ = fsync(fd)
        Darwin.close(fd)
        guard rename(fresh, path) == 0 else {
            let reason = String(cString: strerror(errno))
            unlink(fresh)
            throw EngineError.fatal("codex-computer-use: cannot replace token file \(path): \(reason)")
        }
        return path
    }

    // MARK: the LaunchAgent and status

    static func agentPlist(port: Int, bind: String = defaultBind,
                           environment: [String: String] = Config.environment) -> [String: Any] {
        var forwarded: [String: String] = [:]
        for key in forwardedEnvironment {
            if let value = environment[key], !value.isEmpty { forwarded[key] = value }
        }
        let state = stateDirForRead(environment)
        return [
            "Label": agentLabel,
            // Port and address are both spelled out: what the agent finds in launchd's
            // environment (`launchctl setenv CUA_HTTP_BIND …`) must not move it to a
            // place that neither this file nor `--http-status` shows.
            "ProgramArguments": [Config.entry, "--http", "--port", String(port), "--bind", bind],
            "EnvironmentVariables": forwarded,
            "RunAtLoad": true,
            "KeepAlive": true,
            "ThrottleInterval": agentThrottle,
            "StandardOutPath": "/dev/null",
            "StandardErrorPath": Config.join(state, logName),
        ]
    }

    static func agentPlistText(port: Int, bind: String = defaultBind,
                               environment: [String: String] = Config.environment) -> String {
        Guard.plistText(agentPlist(port: port, bind: bind, environment: environment))
    }

    static func pid(in printed: String) -> Int? {
        let mark = "\tpid = "
        guard let raw = printed.components(separatedBy: "\n").first(where: { $0.hasPrefix(mark) })?
            .dropFirst(mark.count).trimmingCharacters(in: .whitespaces),
              let number = Int(raw), number > 0 else { return nil }
        return number
    }

    private static func storedPlist() -> [String: Any]? {
        guard let data = Files.read(agentPlistPath()),
              let held = try? PropertyListSerialization.propertyList(from: data, format: nil) as? [String: Any],
              held["Label"] as? String == agentLabel else { return nil }
        return held
    }

    /// The state folder the installed agent runs with: the one its plist names, else
    /// the default (never the caller's own override, which the agent does not see).
    private static func agentStateDir(_ held: [String: Any]?) -> String? {
        guard let held else { return nil }
        let forwarded = held["EnvironmentVariables"] as? [String: String]
        if let named = Config.given(forwarded?["CUA_MCP_STATE_DIR"]) { return Config.expandUser(named) }
        var plain = Config.environment
        plain["CUA_MCP_STATE_DIR"] = nil
        return stateDirForRead(plain)
    }

    private static func argument(_ flag: String, in held: [String: Any]?) -> String? {
        guard let arguments = held?["ProgramArguments"] as? [String] else { return nil }
        for (index, argument) in arguments.enumerated() {
            if argument == flag, index + 1 < arguments.count { return arguments[index + 1] }
            if argument.hasPrefix(flag + "=") { return String(argument.dropFirst(flag.count + 1)) }
        }
        return nil
    }

    private static func portInPlist(_ held: [String: Any]?) -> Int? {
        argument("--port", in: held).flatMap(parsePort)
    }

    /// The address the installed agent listens on: 127.0.0.1 when its plist names none
    /// (one written before the address could be chosen).
    private static func bindInPlist(_ held: [String: Any]?) -> String? {
        guard held != nil else { return nil }
        guard let named = argument("--bind", in: held) else { return defaultBind }
        return parseBind(named)
    }

    /// The port and the address of the agent as installed, for a command that names
    /// neither: installing again is how the listener is restarted, and that must not
    /// move it.
    static func installedPlace() -> (port: Int?, bind: String?) {
        let held = storedPlist()
        return (portInPlist(held), bindInPlist(held))
    }

    /// Write `com.codex-computer-use.http` and (re)load it, creating the token file
    /// when missing. Refuses without a stand-in before touching files or `launchctl`.
    static func installAgent(port: Int, bind: String = defaultBind,
                             _ log: Guard.Log? = nil) -> (ok: Bool, answer: [String: Any]?, detail: String) {
        guard Guard.shimEntry() != nil else { return (false, nil, Guard.noStandIn) }
        let state = Config.stateDir()
        let tokenFile: String
        // A listener that moves leaves its old place empty, and a client still
        // registered there goes on sending the token to whoever binds it next. So the
        // token that was good at the old place stops being good.
        let held = storedPlist()
        let moved = held != nil && (portInPlist(held) != port || bindInPlist(held) != bind)
        do {
            if moved {
                guard let fresh = randomToken() else {
                    return (false, nil, "codex-computer-use: cannot generate a random token")
                }
                tokenFile = try storeToken(fresh, in: state)
                log?("the listener moves: replaced \(tokenFile), the token that was good at the old place is not any more")
                Audit.write((try? Policy.load()) ?? Policy(), ["event": "http_token", "source": "random", "moved": true])
            } else {
                _ = try loadOrCreateToken(in: state)
                tokenFile = Config.join(state, tokenName)
            }
        } catch {
            return (false, nil, (error as? EngineError)?.message ?? error.localizedDescription)
        }
        let path = agentPlistPath()
        do {
            try FileManager.default.createDirectory(
                atPath: (path as NSString).deletingLastPathComponent, withIntermediateDirectories: true)
            try agentPlistText(port: port, bind: bind).write(toFile: path, atomically: false, encoding: .utf8)
            log?("installed LaunchAgent \(path)")
        } catch {
            return (false, nil, "cannot write \(path): \(error.localizedDescription)")
        }
        if let problem = reload(path) { return (false, nil, problem) }
        if !isLoopback(bind) {
            log?("listening beyond this Mac (\(bind)): whoever can reach that address and holds the token "
                + "drives this Mac, and the token crosses the network unencrypted")
        }
        let report: [String: Any] = [
            "url": url(bind: bind, port: port),
            "tokenFile": tokenFile,
            "label": agentLabel,
            "port": port,
            "bind": bind,
            "tokenReplaced": moved,
        ]
        return (true, report, path)
    }

    /// Unload the job and load the plist at `path`: nil, or why launchd would not.
    private static func reload(_ path: String) -> String? {
        unload()
        var loaded = runLaunchctl(["bootstrap", Guard.domain(), path])
        var asked = 0
        // The same moment from the other side: a job that `print` no longer shows and
        // launchd has still not let go of.
        while let refused = loaded, refused.status != 0, refused.err.contains("Input/output error"), asked < goneSteps {
            pause(goneStep)
            asked += 1
            loaded = runLaunchctl(["bootstrap", Guard.domain(), path])
        }
        if loaded?.status != 0 {
            let reason = loaded?.err.trimmingCharacters(in: .whitespacesAndNewlines) ?? "launchctl failed"
            return "launchctl bootstrap failed: \(reason.isEmpty ? "launchctl failed" : reason)"
        }
        return nil
    }

    /// Replace the token, with `custom` or (nil) a new random one, where the installed
    /// agent keeps it, else where this caller would; a loaded listener is started
    /// again, since it reads the token once. The plist is not rewritten: the agent
    /// keeps the place and the state folder it was installed with. Nothing here says
    /// what the token is.
    static func replaceToken(_ custom: [UInt8]?, _ log: Guard.Log? = nil) -> (ok: Bool, answer: [String: Any]?, detail: String) {
        guard Guard.shimEntry() != nil else { return (false, nil, Guard.noStandIn) }
        if let custom, let problem = tokenProblem(custom) { return (false, nil, "codex-computer-use: \(problem)") }
        guard let token = custom ?? randomToken() else {
            return (false, nil, "codex-computer-use: cannot generate a random token")
        }
        let held = storedPlist()
        let tokenFile: String
        do {
            tokenFile = try storeToken(token, in: agentStateDir(held) ?? Config.stateDir())
        } catch {
            return (false, nil, (error as? EngineError)?.message ?? error.localizedDescription)
        }
        log?("replaced \(tokenFile)")
        Audit.write((try? Policy.load()) ?? Policy(), ["event": "http_token", "source": custom == nil ? "random" : "custom"])
        var restarted = false
        if held != nil, runLaunchctl(["print", agentTarget()])?.status == 0 {
            if let problem = reload(agentPlistPath()) {
                return (false, nil, "the token was replaced, but the listener did not start again: \(problem)")
            }
            restarted = true
        }
        return (true, ["tokenFile": tokenFile, "source": custom == nil ? "random" : "custom", "restarted": restarted],
                tokenFile)
    }

    /// How often a job told to go is looked at, and how many times: five seconds in all.
    static let goneStep: TimeInterval = 0.1
    static let goneSteps = 50

    /// Unload the job and come back once launchd no longer knows it, or after
    /// `goneSteps` looks (false then).
    ///
    /// launchd answers `bootout` at once and takes the job apart afterwards. Until it
    /// has, the job still prints as loaded and a `bootstrap` of the same label fails
    /// with "5: Input/output error": turning the listener off and straight on again
    /// did exactly that.
    @discardableResult
    static func unload() -> Bool {
        _ = runLaunchctl(["bootout", agentTarget()])
        for _ in 0..<goneSteps {
            if runLaunchctl(["print", agentTarget()])?.status != 0 { return true }
            pause(goneStep)
        }
        return runLaunchctl(["print", agentTarget()])?.status != 0
    }

    /// Unload `com.codex-computer-use.http`, delete its plist, and delete the token
    /// file. Exits 0 when nothing was present; refuses without a stand-in first.
    static func uninstallAgent(_ log: Guard.Log? = nil) -> (Bool, String) {
        guard Guard.shimEntry() != nil else { return (false, Guard.noStandIn) }
        // The agent's token and this caller's: one file unless they were given
        // different state folders, and then neither is left behind.
        var tokens = [Config.join(stateDirForRead(), tokenName)]
        if let installed = agentStateDir(storedPlist()).map({ Config.join($0, tokenName) }), !tokens.contains(installed) {
            tokens.insert(installed, at: 0)
        }
        // And what a replacement that was cut short left beside each: it holds a token.
        tokens += tokens.map { $0 + newSuffix }
        unload()
        for target in [agentPlistPath()] + tokens {
            if unlink(target) == 0 {
                log?("removed \(target)")
            } else if errno != ENOENT {
                return (false, "could not remove \(target): \(Py.osError(errno, target))")
            }
        }
        return (true, "HTTP LaunchAgent removed")
    }

    /// Read-only status of the HTTP LaunchAgent and token file. Changes nothing,
    /// starts nothing, and never reads or returns the token.
    public static func status() -> [String: Any] {
        let held = storedPlist()
        let installed = held != nil
        let envPort = Config.given(Config.environment["CUA_HTTP_PORT"]).flatMap(parsePort)
        let port = portInPlist(held) ?? envPort ?? defaultPort
        let envBind = Config.given(Config.environment["CUA_HTTP_BIND"]).flatMap(parseBind)
        let bind = bindInPlist(held) ?? envBind ?? defaultBind
        let tokenFile = Config.join(agentStateDir(held) ?? stateDirForRead(), tokenName)
        var linkInfo = stat()
        let tokenPresent = lstat(tokenFile, &linkInfo) == 0 && (linkInfo.st_mode & S_IFMT) == S_IFREG
        let printed = runLaunchctl(["print", agentTarget()])
        let loaded = printed?.status == 0
        let jobState = loaded ? Guard.state(in: printed?.out ?? "") : nil
        let jobPid = loaded ? pid(in: printed?.out ?? "") : nil
        return [
            "installed": installed,
            "loaded": loaded,
            "state": jobState ?? NSNull(),
            "pid": jobPid ?? NSNull(),
            "port": port,
            "bind": bind,
            "url": url(bind: bind, port: port),
            "tokenFile": tokenFile,
            "tokenPresent": tokenPresent,
        ]
    }

    // MARK: audit throttle for refused HTTP requests

    /// Refusals in the audit log: one `http_refused` line when the first comes, then
    /// at most one every ten minutes, each with how many were refused for which
    /// reason since the line before. Being refused takes no token, so anyone on this
    /// Mac can cause these, and a line apiece would push the tool calls out of a log
    /// that keeps a megabyte.
    final class RefusalThrottle {
        private let lock = NSLock()
        private let window: TimeInterval
        private let now: () -> TimeInterval
        private var counts: [String: Int] = [:]
        private var lastWritten: TimeInterval?

        init(window: TimeInterval = HTTP.refusalWindow,
             now: @escaping () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }) {
            self.window = window
            self.now = now
        }

        /// What has been counted, handed over for writing. Called with the lock held.
        private func take() -> [String: Int] {
            defer {
                counts = [:]
                lastWritten = now()
            }
            return counts
        }

        /// `policy` is only read when a line is written.
        func record(_ why: String, policy: @autoclosure () -> Policy) {
            lock.lock()
            counts[why, default: 0] += 1
            let due = lastWritten.map { now() - $0 >= window } ?? true
            let pending = due ? take() : nil
            lock.unlock()
            if let pending { Audit.write(policy(), ["event": "http_refused", "counts": pending]) }
        }

        /// The server is stopping: what was counted since the last line is written now.
        func flush(policy: @autoclosure () -> Policy) {
            lock.lock()
            let pending = counts.isEmpty ? nil : take()
            lock.unlock()
            if let pending { Audit.write(policy(), ["event": "http_refused", "counts": pending]) }
        }
    }

    // MARK: HTTP response & pure request validation (rules 1-17)

    struct Answer: Equatable {
        let status: Int
        let headers: [(String, String)]
        let body: String

        var headerMap: [String: String] {
            var out: [String: String] = [:]
            for (name, value) in headers { out[name] = value }
            return out
        }

        static func reasonPhrase(_ status: Int) -> String {
            switch status {
            case 200: return "OK"
            case 202: return "Accepted"
            case 400: return "Bad Request"
            case 401: return "Unauthorized"
            case 403: return "Forbidden"
            case 404: return "Not Found"
            case 405: return "Method Not Allowed"
            case 411: return "Length Required"
            case 413: return "Payload Too Large"
            case 415: return "Unsupported Media Type"
            case 431: return "Request Header Fields Too Large"
            case 503: return "Service Unavailable"
            case 505: return "HTTP Version Not Supported"
            default: return "Error"
            }
        }

        static func fixedErrorWords(_ status: Int) -> String {
            switch status {
            case 400: return "bad request"
            case 401: return "authentication required"
            case 403: return "forbidden request"
            case 404: return "not found"
            case 405: return "method not allowed"
            case 411: return "length required"
            case 413: return "payload too large"
            case 415: return "unsupported media type"
            case 431: return "headers too large"
            case 503: return "service unavailable"
            case 505: return "version not supported"
            default: return "request failed"
            }
        }

        static func make(status: Int, extraHeaders: [(String, String)] = [], body: String) -> Answer {
            let bodyByteCount = body.utf8.count
            var headers: [(String, String)] = [
                ("Connection", "close"),
                ("Cache-Control", "no-store"),
                ("X-Content-Type-Options", "nosniff"),
            ]
            if bodyByteCount > 0 {
                headers.append(("Content-Type", "application/json"))
            }
            headers.append(("Content-Length", String(bodyByteCount)))
            headers.append(contentsOf: extraHeaders)
            return Answer(status: status, headers: headers, body: body)
        }

        static func error(_ status: Int, extraHeaders: [(String, String)] = [],
                          customBody: String? = nil) -> Answer {
            let body = customBody ?? #"{"error":"\#(fixedErrorWords(status))"}"#
            return make(status: status, extraHeaders: extraHeaders, body: body)
        }

        func serialized() -> Data {
            var head = "HTTP/1.1 \(status) \(Answer.reasonPhrase(status))\r\n"
            for (name, value) in headers {
                head += "\(name): \(value)\r\n"
            }
            head += "\r\n"
            var data = Data(head.utf8)
            if !body.isEmpty { data.append(contentsOf: body.utf8) }
            return data
        }

        static func == (lhs: Answer, rhs: Answer) -> Bool {
            lhs.status == rhs.status && lhs.body == rhs.body
                && lhs.headers.count == rhs.headers.count
                && zip(lhs.headers, rhs.headers).allSatisfy { $0.0 == $1.0 && $0.1 == $1.1 }
        }
    }

    struct Header {
        let nameLower: String
        let valueBytes: [UInt8]
    }

    struct ValidHead {
        let headEnd: Int
        let contentLength: Int
        let headers: [Header]
    }

    enum HeadOutcome {
        case needMore
        case refused(Answer, why: String)
        case valid(ValidHead)
    }

    enum Decision {
        case refused(Answer, why: String)
        case accepted(Answer)
        case dispatch(message: [String: Any], id: Any, method: String, params: [String: Any])
    }

    /// Pure decision from raw request bytes, the address and port the connection
    /// came in on, and the token to either an immediate HTTP answer or a parsed
    /// JSON-RPC request.
    static func decide(_ raw: Data, address: String = defaultBind, port: Int, token: [UInt8]) -> Decision {
        switch inspectHead(raw, address: address, port: port, token: token, complete: true) {
        case .needMore:
            return .refused(Answer.error(400), why: "request_line")
        case .refused(let answer, let why):
            return .refused(answer, why: why)
        case .valid(let head):
            return inspectBody(raw, head: head)
        }
    }

    /// Evaluate rules 1-14 on the bytes received so far. When `complete` is false and
    /// the empty line has not arrived yet (still within 16,384 bytes and 64 headers),
    /// `.needMore` tells the socket reader to keep reading.
    ///
    /// `address` is this end of the connection: 127.0.0.1 unless the listener was
    /// given another address, and with a listener on every address the one this
    /// client reached it at.
    static func inspectHead(_ data: Data, address: String = defaultBind, port: Int, token: [UInt8],
                            complete: Bool) -> HeadOutcome {
        let scanLimit = min(data.count, maxHeadBytes + 2)
        let prefix = [UInt8](data.prefix(scanLimit))
        var lines: [ArraySlice<UInt8>] = []
        var lineStart = 0
        var headEnd: Int?

        for index in 0..<prefix.count where prefix[index] == 0x0A {
            let line = prefix[lineStart...index]
            if lines.isEmpty {
                lines.append(line)
            } else {
                let bodyCount = line.count >= 2 && line[line.endIndex - 2] == 0x0D ? line.count - 2 : line.count - 1
                if bodyCount == 0 {
                    headEnd = index + 1
                    lines.append(line)
                    break
                }
                lines.append(line)
                if lines.count - 1 > maxHeaderLines {
                    return .refused(Answer.error(431), why: "head_too_large")
                }
            }
            lineStart = index + 1
        }

        guard let headEnd else {
            if data.count > maxHeadBytes {
                return .refused(Answer.error(431), why: "head_too_large")
            }
            return complete ? .refused(Answer.error(400), why: "request_line") : .needMore
        }
        // Rule 1: head up to and including the empty line is <= 16,384 bytes and <= 64 headers.
        if headEnd > maxHeadBytes || lines.count - 2 > maxHeaderLines {
            return .refused(Answer.error(431), why: "head_too_large")
        }

        // Rule 2: every line ends in CRLF with no bare CR or LF; no control characters
        // anywhere in the head except HT inside a header line.
        var strippedLines: [ArraySlice<UInt8>] = []
        strippedLines.reserveCapacity(lines.count)
        for (lineIndex, line) in lines.enumerated() {
            guard line.count >= 2, line[line.endIndex - 2] == 0x0D, line[line.endIndex - 1] == 0x0A else {
                return .refused(Answer.error(400), why: "request_line")
            }
            let content = line[line.startIndex..<(line.endIndex - 2)]
            let allowTab = lineIndex > 0 && lineIndex < lines.count - 1
            for byte in content {
                if byte == 0x0D || byte == 0x7F || (byte <= 0x1F && !(allowTab && byte == 0x09)) {
                    return .refused(Answer.error(400), why: "request_line")
                }
            }
            strippedLines.append(content)
        }

        // Rule 2: request line is METHOD SP TARGET SP HTTP/1.1 CRLF.
        let requestParts = strippedLines[0].split(separator: 0x20, omittingEmptySubsequences: false)
        guard requestParts.count == 3 else {
            return .refused(Answer.error(400), why: "request_line")
        }
        let methodBytes = requestParts[0], targetBytes = requestParts[1], versionBytes = requestParts[2]
        guard (1...maxMethodLength).contains(methodBytes.count),
              methodBytes.allSatisfy({ (0x41...0x5A).contains($0) }),
              (1...maxTargetLength).contains(targetBytes.count),
              targetBytes.allSatisfy({ (0x21...0x7E).contains($0) }) else {
            return .refused(Answer.error(400), why: "request_line")
        }
        if !versionBytes.elementsEqual("HTTP/1.1".utf8) {
            if isOtherHTTPVersion(versionBytes) {
                return .refused(Answer.error(505), why: "http_version")
            }
            return .refused(Answer.error(400), why: "request_line")
        }

        // Rule 3: each header is `tchar+ ":" OWS value OWS`, no folding.
        var headers: [Header] = []
        headers.reserveCapacity(strippedLines.count - 2)
        for headerLine in strippedLines[1..<(strippedLines.count - 1)] {
            guard let first = headerLine.first, first != 0x20, first != 0x09,
                  let colon = headerLine.firstIndex(of: 0x3A), colon > headerLine.startIndex else {
                return .refused(Answer.error(400), why: "header")
            }
            let rawName = headerLine[headerLine.startIndex..<colon]
            guard rawName.allSatisfy(isTokenChar) else {
                return .refused(Answer.error(400), why: "header")
            }
            let lowerBytes = rawName.map { (0x41...0x5A).contains($0) ? $0 + 32 : $0 }
            let nameLower = String(decoding: lowerBytes, as: UTF8.self)
            let rawValue = headerLine[headerLine.index(after: colon)..<headerLine.endIndex]
            headers.append(Header(nameLower: nameLower, valueBytes: trimOWS(rawValue)))
        }

        // Rule 4: Host appears exactly once.
        let hosts = headers.filter { $0.nameLower == "host" }
        guard hosts.count == 1 else {
            return .refused(Answer.error(400), why: "host_header")
        }

        // Rule 5: Host is <address>:<port>, the numbers the connection came in on. A
        // name never passes, so a page that points its own name at this Mac gets
        // nowhere. Nor does `localhost`: a client given that name may try ::1 first,
        // where this server does not listen and anyone may, and the token is in the
        // request it sends there. A URL that never works is not kept.
        guard isAllowedHost(hosts[0].valueBytes, address: address, port: port) else {
            return .refused(Answer.error(403), why: "host")
        }

        // Rule 6: no Origin header of any kind.
        guard !headers.contains(where: { $0.nameLower == "origin" }) else {
            return .refused(Answer.error(403), why: "origin")
        }

        // Rule 7: Authorization appears once and is Bearer <token>.
        let auths = headers.filter { $0.nameLower == "authorization" }
        guard auths.count == 1, isValidBearer(auths[0].valueBytes, token: token) else {
            return .refused(Answer.error(401, extraHeaders: [("WWW-Authenticate", "Bearer")]), why: "token")
        }

        // Rule 8: target is /mcp.
        guard targetBytes.elementsEqual("/mcp".utf8) else {
            return .refused(Answer.error(404), why: "path")
        }

        // Rule 9: method is POST.
        guard methodBytes.elementsEqual("POST".utf8) else {
            return .refused(Answer.error(405, extraHeaders: [("Allow", "POST")]), why: "method")
        }

        // Rule 10: no Transfer-Encoding header.
        guard !headers.contains(where: { $0.nameLower == "transfer-encoding" }) else {
            return .refused(Answer.error(400), why: "transfer_encoding")
        }

        // Rule 11: Content-Length appears.
        let lengths = headers.filter { $0.nameLower == "content-length" }
        guard !lengths.isEmpty else {
            return .refused(Answer.error(411), why: "length_required")
        }

        // Rule 12: Content-Length appears once and is 1-9 ASCII digits.
        let lengthBytes = lengths[0].valueBytes
        guard lengths.count == 1, (1...9).contains(lengthBytes.count),
              lengthBytes.allSatisfy({ (0x30...0x39).contains($0) }),
              let contentLength = Int(String(decoding: lengthBytes, as: UTF8.self)) else {
            return .refused(Answer.error(400), why: "content_length")
        }

        // Rule 13: Content-Length <= 8,388,608 (decided before reading the body).
        guard contentLength <= maxBodyBytes else {
            return .refused(Answer.error(413), why: "body_too_large")
        }

        // Rule 14: Content-Type appears once and its media type is application/json.
        let contentTypes = headers.filter { $0.nameLower == "content-type" }
        guard contentTypes.count == 1, isApplicationJSON(contentTypes[0].valueBytes) else {
            return .refused(Answer.error(415), why: "content_type")
        }

        return .valid(ValidHead(headEnd: headEnd, contentLength: contentLength, headers: headers))
    }

    /// Evaluate rules 15-17 and classify the JSON-RPC object once the body is in hand.
    static func inspectBody(_ data: Data, head: ValidHead) -> Decision {
        // Rule 15: exactly Content-Length bytes of valid UTF-8 JSON (bytes past it ignored).
        guard data.count >= head.headEnd + head.contentLength else {
            return .refused(Answer.error(400, customBody: parseErrorBody), why: "json")
        }
        let bodyData = data.subdata(in: head.headEnd..<(head.headEnd + head.contentLength))
        let ordered: OrderedJSON
        do {
            let text = try Py.decodeUTF8(bodyData)
            ordered = try Py.loads(text, allowNaN: false)
        } catch {
            return .refused(Answer.error(400, customBody: parseErrorBody), why: "json")
        }

        // Rule 16: JSON is an object (batches and scalars refused).
        guard case .object = ordered, let message = ordered.plain as? [String: Any] else {
            return .refused(Answer.error(400, customBody: invalidRequestBody), why: "jsonrpc")
        }

        // Rule 17: MCP-Protocol-Version, when present, appears once and is supported.
        let versions = head.headers.filter { $0.nameLower == "mcp-protocol-version" }
        if !versions.isEmpty {
            guard versions.count == 1,
                  let version = try? Py.decodeUTF8(Data(versions[0].valueBytes)),
                  MCP.protocols.contains(version) else {
                return .refused(Answer.error(400), why: "protocol_version")
            }
        }

        guard let rawMethod = message["method"] else {
            // No method: a JSON-RPC response.
            return .accepted(Answer.make(status: 202, body: ""))
        }
        guard let method = rawMethod as? String, !method.isEmpty else {
            return .refused(Answer.error(400, customBody: invalidRequestBody), why: "jsonrpc")
        }
        if let id = message["id"] {
            let params = message["params"] as? [String: Any] ?? [:]
            return .dispatch(message: message, id: id, method: method, params: params)
        }
        // String method and no id: a JSON-RPC notification.
        return .accepted(Answer.make(status: 202, body: ""))
    }

    // MARK: byte-level header helpers

    private static func isOtherHTTPVersion(_ bytes: ArraySlice<UInt8>) -> Bool {
        guard bytes.count == 8, bytes.starts(with: "HTTP/".utf8) else { return false }
        let major = bytes[bytes.startIndex + 5]
        let dot = bytes[bytes.startIndex + 6]
        let minor = bytes[bytes.startIndex + 7]
        return (0x30...0x39).contains(major) && dot == 0x2E && (0x30...0x39).contains(minor)
    }

    static func isTokenChar(_ byte: UInt8) -> Bool {
        switch byte {
        case 0x30...0x39, 0x41...0x5A, 0x61...0x7A:
            return true
        case 0x21, 0x23, 0x24, 0x25, 0x26, 0x27, 0x2A, 0x2B, 0x2D, 0x2E,
             0x5E, 0x5F, 0x60, 0x7C, 0x7E:
            // ! # $ % & ' * + - . ^ _ ` | ~
            return true
        default:
            return false
        }
    }

    private static func trimOWS(_ bytes: ArraySlice<UInt8>) -> [UInt8] {
        var start = bytes.startIndex
        var end = bytes.endIndex
        while start < end, bytes[start] == 0x20 || bytes[start] == 0x09 { start += 1 }
        while end > start, bytes[end - 1] == 0x20 || bytes[end - 1] == 0x09 { end -= 1 }
        return Array(bytes[start..<end])
    }

    private static func asciiLower(_ bytes: ArraySlice<UInt8>) -> [UInt8] {
        bytes.map { (0x41...0x5A).contains($0) ? $0 + 32 : $0 }
    }

    private static func isAllowedHost(_ bytes: [UInt8], address: String, port: Int) -> Bool {
        // What is not a plain IPv4 address (a connection whose end could not be read)
        // matches nothing.
        parseBind(address) != nil && address != anyBind && bytes.elementsEqual("\(address):\(port)".utf8)
    }

    private static func isValidBearer(_ bytes: [UInt8], token: [UInt8]) -> Bool {
        guard bytes.count >= 7 else {
            _ = tokenMatches([][...], token)
            return false
        }
        let scheme = asciiLower(bytes[0..<6])
        let schemeOK = scheme.elementsEqual("bearer".utf8) && bytes[6] == 0x20
        let tokenOK = tokenMatches(bytes[7...], token)
        return schemeOK && tokenOK
    }

    private static func isApplicationJSON(_ bytes: [UInt8]) -> Bool {
        let end = bytes.firstIndex(of: 0x3B) ?? bytes.endIndex
        let media = trimOWS(bytes[0..<end])
        return asciiLower(media[...]).elementsEqual("application/json".utf8)
    }
}
