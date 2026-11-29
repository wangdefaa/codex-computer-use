import CryptoKit
import Foundation

/// One end of a unix socket that carries one JSON object a line.
final class Connection {
    let descriptor: Int32
    private var buffer = Data()

    init(_ descriptor: Int32) { self.descriptor = descriptor }

    static func address(_ path: String) -> sockaddr_un? {
        var address = sockaddr_un()
        address.sun_family = sa_family_t(AF_UNIX)
        let bytes = Array(path.utf8)
        guard bytes.count < MemoryLayout.size(ofValue: address.sun_path) else { return nil }
        withUnsafeMutableBytes(of: &address.sun_path) { $0.copyBytes(from: bytes) }
        return address
    }

    /// Run `body` (connect or bind) on a socket and the address of `path`.
    static func with(_ path: String, _ body: (Int32, UnsafePointer<sockaddr>, socklen_t) -> Int32) -> Int32? {
        guard var address = address(path) else { return nil }
        let descriptor = socket(AF_UNIX, SOCK_STREAM, 0)
        guard descriptor >= 0 else { return nil }
        let done = withUnsafePointer(to: &address) { pointer in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                body(descriptor, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        if done != 0 { Darwin.close(descriptor); return nil }
        return descriptor
    }

    /// True when the process on the other end runs as this user.
    func sameUser() -> Bool {
        var credentials = xucred()
        var length = socklen_t(MemoryLayout<xucred>.size)
        guard getsockopt(descriptor, SOL_LOCAL, LOCAL_PEERCRED, &credentials, &length) == 0 else { return false }
        return credentials.cr_version == XUCRED_VERSION && credentials.cr_uid == getuid()
    }

    /// Seam for reading `LOCAL_PEERPID`, so a test can verify the fallback when the
    /// kernel does not give a pid.
    static var peerPIDReader: (Int32) -> Int32? = { descriptor in
        var pid: pid_t = 0
        var length = socklen_t(MemoryLayout<pid_t>.size)
        guard getsockopt(descriptor, SOL_LOCAL, LOCAL_PEERPID, &pid, &length) == 0,
              length == socklen_t(MemoryLayout<pid_t>.size), pid > 0 else { return nil }
        return pid
    }

    /// The pid of the process at the other end of this unix socket, from the kernel.
    func peerPID() -> Int32? { Connection.peerPIDReader(descriptor) }

    /// How long a read or a write may take; nil for as long as it takes.
    func limit(_ seconds: TimeInterval?) {
        var time = timeval(tv_sec: Int(seconds ?? 0), tv_usec: 0)
        setsockopt(descriptor, SOL_SOCKET, SO_RCVTIMEO, &time, socklen_t(MemoryLayout<timeval>.size))
        setsockopt(descriptor, SOL_SOCKET, SO_SNDTIMEO, &time, socklen_t(MemoryLayout<timeval>.size))
    }

    func send(_ message: [String: Any]) -> Bool {
        let bytes = Array((JSON.dumps(message) + "\n").utf8)
        var sent = 0
        while sent < bytes.count {
            let wrote = bytes.withUnsafeBytes { write(descriptor, $0.baseAddress! + sent, bytes.count - sent) }
            if wrote <= 0 {
                if wrote < 0, errno == EINTR { continue }
                return false
            }
            sent += wrote
        }
        return true
    }

    /// The next message, or nil when the peer is gone or sent something else.
    func receive() -> [String: Any]? {
        var chunk = [UInt8](repeating: 0, count: 65536)
        while true {
            if let newline = buffer.firstIndex(of: 0x0A) {
                let line = buffer.subdata(in: buffer.startIndex..<newline)
                buffer.removeSubrange(buffer.startIndex...newline)
                return JSON.parse(line) as? [String: Any]
            }
            guard buffer.count <= Daemon.maxLine else { return nil }
            let got = read(descriptor, &chunk, chunk.count)
            if got <= 0 {
                if got < 0, errno == EINTR { continue }
                return nil
            }
            buffer.append(contentsOf: chunk[0..<got])
        }
    }

    func close() { Darwin.close(descriptor) }
}

/// A resident process for the command line, so that consecutive `--call`s share one
/// bridge.
///
/// The Computer Use service exits when its last client disconnects, and launchd keeps
/// a second between two starts of it. A call that brings its own bridge therefore
/// pays for a service start every time: 0.6 s, or 1.6 s back to back. `--call`
/// instead hands its request to a daemon that keeps the bridge open, starting one
/// when none listens. The daemon is this same program run with `--daemon`; the
/// policy, the approval dialog and the audit log run inside it exactly as they do in
/// a one-off call.
///
/// What keeps it from being a way around anything:
///
/// - Its socket sits in the state directory with mode 0600, and both ends check
///   through LOCAL_PEERCRED that the peer is the same user.
/// - It only serves a caller whose settings are its own: every variable that changes
///   what a call does (state directory, policy file, runtime) goes into a digest that
///   must match. Otherwise the caller runs the tool itself.
/// - It serves one request at a time and turns everyone else away at once. A caller
///   that is turned away runs the tool itself, so while the daemon shows an approval
///   dialog the approval lock refuses that caller as it refuses any other process.
/// - Nothing but the bridge outlives a request: the policy file is read again for
///   each one and approvals held in memory are dropped. A run of calls through the
///   daemon may do what the same calls as separate processes may.
/// - It leaves after `CUA_DAEMON_IDLE` seconds without a request (600; 0 turns the
///   daemon off), and when the program on disk is no longer the one it was started
///   from. The Python engine's daemon speaks the same lines on the same socket, and
///   is to this one simply another build: each turns the other's callers away and
///   makes room.
enum Daemon {
    static let socketName = "daemon.sock"
    static let lockName = "daemon.lock"
    static let logName = "daemon.log"
    static let logMaxBytes = 256 * 1024
    static let defaultIdle = 600
    /// A request carries at most one pasted text, a reply at most one screenshot path.
    static let maxLine = 64 * 1024 * 1024
    static let startWait: TimeInterval = 5
    /// Variables that change what a call does. CUA_DAEMON_IDLE, CUA_HTTP_IDLE,
    /// CUA_STDIO_IDLE and CUA_HTTP_PORT only govern the resident listeners, so a
    /// caller with another value is still served.
    static let settingsPrefixes = ["CUA_", "CODEX_", "SKY_CUA_", "NODE_REPL_"]
    static let settingsExcluded: Set<String> = ["CUA_DAEMON_IDLE", "CUA_HTTP_IDLE", "CUA_HTTP_PORT", "CUA_HTTP_BIND",
                                                "CUA_STDIO_IDLE"]

    /// The daemon accepted a request and went away before answering it.
    struct Lost: Error {
        let message = "the daemon stopped before answering; the action may or may "
            + "not have run. Check with get_app_state before repeating it."
    }

    /// More seconds than anything stays up; a larger number asked for is this one
    /// (and not a trap in the conversion to Int).
    static let longestIdle: Double = 1_000_000_000

    /// How long a daemon waits for the next request; 0 means no daemon at all.
    static func idleSeconds(_ environment: [String: String] = Config.environment) -> Int {
        let raw = (environment["CUA_DAEMON_IDLE"] ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        guard !raw.isEmpty, let seconds = Double(raw), seconds.isFinite else { return defaultIdle }
        return Int(min(max(seconds, 0), longestIdle))
    }

    static func socketPath() -> String { Config.join(Config.stateDir(), socketName) }

    private static func digest(_ text: String) -> String {
        SHA256.hash(data: Data(text.utf8)).map { String(format: "%02x", $0) }.joined()
    }

    /// Changes whenever the program on disk does: its path, size and time of change.
    static func build() -> String {
        let path = Config.entry
        guard let stamp = FileStamp(path) else { return digest(path) }
        return digest("\(path):\(stamp.size):\(stamp.seconds):\(stamp.nanoseconds)")
    }

    /// A digest of the environment a call depends on. Never the values themselves.
    static func settings(_ environment: [String: String] = Config.environment) -> String {
        let relevant = environment
            .filter { pair in !settingsExcluded.contains(pair.key) && settingsPrefixes.contains { pair.key.hasPrefix($0) } }
            .sorted { Array($0.key.unicodeScalars).lexicographicallyPrecedes(Array($1.key.unicodeScalars)) }
            .map { [$0.key, $0.value] }
        return digest(JSON.dumps(relevant, ensureASCII: true))
    }

    // MARK: the calling side

    static func connect() -> Connection? {
        guard let descriptor = Connection.with(socketPath(), { Darwin.connect($0, $1, $2) }) else { return nil }
        let connection = Connection(descriptor)
        // The state directory can fall back to a shared temporary folder, where the
        // socket could be somebody else's.
        guard connection.sameUser() else { connection.close(); return nil }
        return connection
    }

    /// Start a daemon and connect to it; nil when it does not come up.
    static func start() -> Connection? {
        let logPath = Config.join(Config.stateDir(), logName)
        Files.rollOver(logPath, limit: logMaxBytes)
        guard let child = detached([Config.entry, "--daemon"], errorsTo: logPath) else { return nil }
        let deadline = Date().addingTimeInterval(startWait)
        while Date() < deadline {
            if let connection = connect() { return connection }
            var status: Int32 = 0
            if waitpid(child, &status, WNOHANG) == child {
                // It left: either another daemon won the race and is the one to talk
                // to, or it cannot run here and nobody is listening.
                return connect()
            }
            usleep(20_000)
        }
        return nil
    }

    /// Start a program in a session of its own, with nothing of ours open in it but
    /// the file its complaints go to.
    static func detached(_ arguments: [String], errorsTo logPath: String) -> pid_t? {
        var actions: posix_spawn_file_actions_t?
        var attributes: posix_spawnattr_t?
        guard posix_spawn_file_actions_init(&actions) == 0, posix_spawnattr_init(&attributes) == 0 else { return nil }
        defer {
            posix_spawn_file_actions_destroy(&actions)
            posix_spawnattr_destroy(&attributes)
        }
        posix_spawn_file_actions_addopen(&actions, STDIN_FILENO, "/dev/null", O_RDONLY, 0)
        posix_spawn_file_actions_addopen(&actions, STDOUT_FILENO, "/dev/null", O_WRONLY, 0)
        posix_spawn_file_actions_addopen(&actions, STDERR_FILENO, logPath, O_WRONLY | O_APPEND | O_CREAT, 0o644)
        posix_spawn_file_actions_addchdir_np(&actions, "/")
        posix_spawnattr_setflags(&attributes, Int16(POSIX_SPAWN_SETSID | POSIX_SPAWN_CLOEXEC_DEFAULT))
        var argv: [UnsafeMutablePointer<CChar>?] = arguments.map { strdup($0) } + [nil]
        defer { argv.forEach { free($0) } }
        var child: pid_t = 0
        guard posix_spawn(&child, arguments[0], &actions, &attributes, &argv, environ) == 0 else { return nil }
        return child
    }

    /// Send one message to a running daemon and return its first answer, if any.
    private static func ask(_ message: [String: Any], timeout: TimeInterval = 5) -> [String: Any]? {
        guard let connection = connect() else { return nil }
        defer { connection.close() }
        connection.limit(timeout)
        return connection.send(message) ? connection.receive() : nil
    }

    /// Have the daemon serve `request`; nil means the caller must do the work itself.
    ///
    /// nil covers every case in which nothing has run: the daemon is turned off,
    /// cannot be reached or started, is busy, or runs under other settings. Once the
    /// daemon has accepted the request its answer is awaited, however long an
    /// approval takes. If it dies first, `Lost` is thrown: the tool may have run and
    /// must not be run again blindly.
    static func call(_ request: [String: Any]) throws -> [String: Any]? {
        guard idleSeconds() > 0 else { return nil }
        var request = request
        request["settings"] = settings()
        request["build"] = build()
        for attempt in 0...1 {
            guard let connection = connect() ?? start() else { return nil }
            let first = connection.send(request) ? connection.receive() : nil
            if JSON.truthy(first?["accepted"]) {
                let reply = connection.receive()
                connection.close()
                guard let reply else { throw Lost() }
                return reply
            }
            connection.close()
            if first?["refused"] as? String != "stale" || attempt > 0 { return nil }
            waitUntilGone()  // another build is on its way out; start this one
        }
        return nil
    }

    static func waitUntilGone(timeout: TimeInterval = 3) {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            guard let connection = connect() else { return }
            connection.close()
            usleep(50_000)
        }
    }

    /// {"pid", "idle"} of the daemon serving this state directory, or nil.
    static func ping() -> [String: Any]? {
        guard let reply = ask(["ping": true]), reply["pid"] != nil else { return nil }
        return reply
    }

    /// Ask the daemon to leave. True when one was running and has gone.
    static func stop() -> Bool {
        guard ask(["stop": true]) != nil else { return false }
        waitUntilGone()
        return true
    }

    /// off | not running | running (pid N): the process that serves `--call`.
    static func report() -> String {
        guard idleSeconds() > 0 else { return "off (CUA_DAEMON_IDLE=0)" }
        guard let resident = ping() else { return "not running" }
        return "running (pid \(JSON.dumps(resident["pid"])))"
    }

    // MARK: the serving side

    /// Accepts connections, serves one request at a time, leaves when idle.
    final class Resident {
        private let handle: ([String: Any], [HostApp]) -> [String: Any]
        private let log: (String) -> Void
        private let idle = Daemon.idleSeconds()
        private let build = Daemon.build()
        private let settings = Daemon.settings()
        private let state = NSLock()
        private var busy = false
        private var leaving = false
        private var lastRequest = ProcessInfo.processInfo.systemUptime

        /// `handle` turns a request, and the apps its sender runs in, into a reply, for
        /// one caller at a time.
        init(handle: @escaping ([String: Any], [HostApp]) -> [String: Any], log: @escaping (String) -> Void) {
            self.handle = handle
            self.log = log
        }

        convenience init(handle: @escaping ([String: Any]) -> [String: Any], log: @escaping (String) -> Void) {
            self.init(handle: { request, _ in handle(request) }, log: log)
        }

        func leave() {
            state.lock()
            leaving = true
            state.unlock()
        }

        private func shouldLeave() -> Bool {
            state.lock()
            defer { state.unlock() }
            return leaving || (!busy && ProcessInfo.processInfo.systemUptime - lastRequest > Double(idle))
        }

        private func takeTurn() -> Bool {
            state.lock()
            defer { state.unlock() }
            if busy { return false }
            busy = true
            return true
        }

        private func isBusy() -> Bool {
            state.lock()
            defer { state.unlock() }
            return busy
        }

        private func listen() -> Int32? {
            let path = Daemon.socketPath()
            unlink(path)
            let previous = umask(0o177)  // the socket is 0600 from the moment it exists
            let descriptor = Connection.with(path) { bind($0, $1, $2) }
            umask(previous)
            guard let descriptor else { return nil }
            guard Darwin.listen(descriptor, 8) == 0 else { Darwin.close(descriptor); return nil }
            return descriptor
        }

        /// Serve until idle or told to leave. Returns the status to exit with.
        func run() -> Int32 {
            guard idle > 0 else {
                log("the daemon is turned off (CUA_DAEMON_IDLE=0)")
                return 1
            }
            let lock = open(Config.join(Config.stateDir(), Daemon.lockName), O_WRONLY | O_APPEND | O_CREAT, 0o644)
            defer { if lock >= 0 { Darwin.close(lock) } }
            // Another daemon already serves this state directory.
            guard lock >= 0, flock(lock, LOCK_EX | LOCK_NB) == 0 else { return 0 }
            guard let listener = listen() else {
                log("the daemon cannot listen on \(Daemon.socketPath()): \(String(cString: strerror(errno)))")
                return 1
            }
            log("daemon listening (pid \(getpid()), leaves after \(idle)s idle)")
            while !shouldLeave() {
                var waiting = pollfd(fd: listener, events: Int16(POLLIN), revents: 0)
                let ready = poll(&waiting, 1, 1000)
                if ready < 0, errno != EINTR { break }
                guard ready > 0 else { continue }
                let accepted = accept(listener, nil, nil)
                guard accepted >= 0 else { continue }
                let connection = Connection(accepted)
                Thread.detachNewThread { [self] in greet(connection) }
            }
            Darwin.close(listener)
            unlink(Daemon.socketPath())
            // Let the request in flight finish its answer, but not hold the exit hostage.
            let deadline = Date().addingTimeInterval(5)
            while isBusy(), Date() < deadline { usleep(50_000) }
            log("daemon leaving")
            return 0
        }

        /// Decide what one connection gets: an answer at once, or a turn at the tools.
        private func greet(_ connection: Connection) {
            guard connection.sameUser() else { connection.close(); return }
            connection.limit(10)
            guard let request = connection.receive() else { connection.close(); return }
            if JSON.truthy(request["ping"]) {
                _ = connection.send(["pid": Int(getpid()), "idle": idle])
            } else if JSON.truthy(request["stop"]) {
                _ = connection.send(["stopping": true])
                leave()
            } else if request["build"] as? String != build || Daemon.build() != build {
                _ = connection.send(["refused": "stale"])
                leave()
            } else if request["settings"] as? String != settings {
                _ = connection.send(["refused": "settings"])
            } else if let hosts = connection.peerPID().flatMap({ Hosts.ancestors(of: $0) }) {
                if takeTurn() {
                    serve(connection, request, hosts: hosts)
                    return
                }
                _ = connection.send(["refused": "busy"])
            } else {
                // Who is asking cannot be told (no pid, or a chain that ends before its
                // root: the sender may be gone already). This process does not answer
                // for them: a caller that is still there runs the tool itself.
                _ = connection.send(["refused": "peer"])
            }
            connection.close()
        }

        private func serve(_ connection: Connection, _ request: [String: Any], hosts: [HostApp]) {
            connection.limit(nil)
            _ = connection.send(["accepted": true])
            _ = connection.send(handle(request, hosts))
            state.lock()
            lastRequest = ProcessInfo.processInfo.systemUptime
            busy = false
            state.unlock()
            connection.close()
        }
    }
}
