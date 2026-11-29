import Foundation

extension HTTP {
    /// Resident loopback HTTP/1.1 server for `cua --http`.
    final class Server {
        let port: Int
        private let token: [UInt8]
        private let service: Service
        private let screenshots: String?
        private let idle: Int
        private let requestTimeout: TimeInterval
        private let errorDrainSeconds: TimeInterval
        private let maxWaiting: Int
        private let log: Service.Log
        private let throttle = RefusalThrottle()

        private let connLock = NSLock()
        private var openConnections = 0

        private let engineLock = NSCondition()
        private var engineActive = false
        /// One request waiting for the engine. `granted` (under `engineLock`) tells
        /// being handed the turn from being woken because the server is stopping.
        private final class Waiter {
            let turn = DispatchSemaphore(value: 0)
            var granted = false
        }
        private var waiters: [Waiter] = []
        private var lastEngineTime = ProcessInfo.processInfo.systemUptime
        private var idleReleased = true
        private var stopping = false
        private var stopSignal: Int32 = 0

        private var wakeRead: Int32 = -1
        private var wakeWrite: Int32 = -1

        init(port: Int, token: [UInt8], service: Service, screenshots: String? = nil,
             idle: Int = HTTP.idleSeconds(), requestTimeout: TimeInterval = HTTP.requestTimeout,
             errorDrainSeconds: TimeInterval = HTTP.errorDrainSeconds,
             maxWaiting: Int = HTTP.maxWaitingRequests,
             log: @escaping Service.Log = Server.logLine) {
            self.port = port
            self.token = token
            self.service = service
            self.screenshots = screenshots
            self.idle = idle
            self.requestTimeout = requestTimeout
            self.errorDrainSeconds = errorDrainSeconds
            self.maxWaiting = maxWaiting
            self.log = log

            var pipeFds: [Int32] = [-1, -1]
            if pipe(&pipeFds) == 0 {
                wakeRead = pipeFds[0]
                wakeWrite = pipeFds[1]
                for end in pipeFds { _ = fcntl(end, F_SETFD, FD_CLOEXEC) }
                let flags = fcntl(wakeWrite, F_GETFL)
                if flags >= 0 { _ = fcntl(wakeWrite, F_SETFL, flags | O_NONBLOCK) }
            }
        }

        deinit {
            if wakeRead >= 0 { Darwin.close(wakeRead) }
            if wakeWrite >= 0 { Darwin.close(wakeWrite) }
        }

        /// Cap `<state>/http.log` at 256 KB, rebinding stderr when launchd pointed it
        /// at that file so output lands in the new generation instead of `.1`.
        static func rollOverLogFile() {
            let path = HTTP.logPath()
            guard Files.size(path) > HTTP.logMaxBytes else { return }
            var fileStat = stat(), errStat = stat()
            let stderrIsLog = stat(path, &fileStat) == 0 && fstat(STDERR_FILENO, &errStat) == 0
                && fileStat.st_dev == errStat.st_dev && fileStat.st_ino == errStat.st_ino
            Files.rollOver(path, limit: HTTP.logMaxBytes)
            if stderrIsLog {
                let replacement = open(path, O_WRONLY | O_APPEND | O_CREAT, 0o644)
                if replacement >= 0 {
                    _ = dup2(replacement, STDERR_FILENO)
                    Darwin.close(replacement)
                }
            }
        }

        /// A line for `http.log`, which is a file and not a host's own stderr: an engine
        /// message can name an app the way a caller spelled it, so it is cut to one
        /// short line. Nobody holding the token can then write lines of their own into
        /// the log, or fill it; the file is rolled over here as well.
        static func logLine(_ message: String) {
            rollOverLogFile()
            Terminal.log(oneLine(message))
        }

        static func oneLine(_ message: String) -> String {
            var flat = String.UnicodeScalarView()
            for scalar in message.unicodeScalars.prefix(300) {
                switch scalar.properties.generalCategory {
                case .control, .format, .lineSeparator, .paragraphSeparator, .surrogate, .privateUse, .unassigned:
                    flat.append(" ")
                default:
                    flat.append(scalar)
                }
            }
            return String(flat)
        }

        /// Bind strictly to IPv4 `127.0.0.1:<port>` with `SO_REUSEADDR` and without `SO_REUSEPORT`.
        static func bindLoopback(port: Int) throws -> Int32 {
            let fd = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP)
            guard fd >= 0 else {
                throw EngineError.fatal("codex-computer-use: cannot open TCP socket: "
                    + String(cString: strerror(errno)))
            }
            // The kernel and the dialog are children of this process: none may inherit
            // the listener, or the port would outlive the server.
            _ = fcntl(fd, F_SETFD, FD_CLOEXEC)
            var yes: Int32 = 1
            var no: Int32 = 0
            _ = setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &yes, socklen_t(MemoryLayout<Int32>.size))
            _ = setsockopt(fd, SOL_SOCKET, SO_REUSEPORT, &no, socklen_t(MemoryLayout<Int32>.size))
            _ = setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &yes, socklen_t(MemoryLayout<Int32>.size))

            var address = sockaddr_in()
            address.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
            address.sin_family = sa_family_t(AF_INET)
            address.sin_port = UInt16(port).bigEndian
            address.sin_addr = in_addr(s_addr: UInt32(INADDR_LOOPBACK).bigEndian)

            let bound = withUnsafePointer(to: &address) { pointer in
                pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                    Darwin.bind(fd, $0, socklen_t(MemoryLayout<sockaddr_in>.size))
                }
            }
            if bound != 0 {
                let reason = String(cString: strerror(errno))
                Darwin.close(fd)
                throw EngineError.fatal("codex-computer-use: cannot bind 127.0.0.1:\(port): \(reason)")
            }
            if Darwin.listen(fd, 32) != 0 {
                let reason = String(cString: strerror(errno))
                Darwin.close(fd)
                throw EngineError.fatal("codex-computer-use: cannot listen on 127.0.0.1:\(port): \(reason)")
            }
            return fd
        }

        /// Signal the accept loop and any reading connections to stop.
        func stop(signal number: Int32 = SIGTERM) {
            engineLock.lock()
            if !stopping {
                stopping = true
                stopSignal = number
            }
            let queued = waiters
            waiters.removeAll()
            engineLock.broadcast()
            engineLock.unlock()
            for waiter in queued { waiter.turn.signal() }
            if wakeWrite >= 0 {
                var byte: UInt8 = 1
                _ = write(wakeWrite, &byte, 1)
            }
        }

        /// Whether a request holds the engine. Read by the self-test.
        var engineBusy: Bool {
            engineLock.lock()
            defer { engineLock.unlock() }
            return engineActive
        }

        private func isStopping() -> Bool {
            engineLock.lock()
            defer { engineLock.unlock() }
            return stopping
        }

        /// Bind and serve until `stop(signal:)` is called. Returns the exit code
        /// (`128 + signum` when stopped by a signal, else `0`).
        func run() throws -> Int32 {
            Server.rollOverLogFile()
            let listener = try Server.bindLoopback(port: port)
            emitLog("http server listening on http://127.0.0.1:\(port)/mcp (pid \(getpid()))")

            while !isStopping() {
                var fds = [pollfd(fd: listener, events: Int16(POLLIN), revents: 0)]
                if wakeRead >= 0 {
                    fds.append(pollfd(fd: wakeRead, events: Int16(POLLIN), revents: 0))
                }
                let ready = poll(&fds, nfds_t(fds.count), 1000)
                if ready < 0 {
                    if errno == EINTR { continue }
                    break
                }
                if isStopping() { break }
                if ready > 0, (fds[0].revents & Int16(POLLIN)) != 0 {
                    let client = accept(listener, nil, nil)
                    if client >= 0 {
                        acceptConnection(client)
                    }
                }
                if idle > 0 {
                    releaseIdleEngineIfNeeded()
                }
            }

            Darwin.close(listener)
            throttle.flush(policy: (try? Policy.load()) ?? Policy())
            shutDownEngine()
            emitLog("http server stopped")

            engineLock.lock()
            let sig = stopSignal
            engineLock.unlock()
            return sig > 0 ? 128 + sig : 0
        }

        /// Enforce the 16-connection cap on `client` and serve it on a detached thread.
        func acceptConnection(_ client: Int32) {
            // Before anything else, and on the thread that accepted it: a child the
            // engine starts meanwhile must not inherit a client's connection.
            _ = fcntl(client, F_SETFD, FD_CLOEXEC)
            connLock.lock()
            if openConnections >= HTTP.maxOpenConnections {
                connLock.unlock()
                Darwin.close(client)
                return
            }
            openConnections += 1
            connLock.unlock()

            Thread.detachNewThread { [self] in
                defer {
                    Darwin.close(client)
                    connLock.lock()
                    openConnections -= 1
                    connLock.unlock()
                }
                serveConnection(fd: client)
            }
        }

        /// Handle a single request on an open descriptor (does not close `fd`; caller owns close).
        func serveConnection(fd: Int32) {
            var yes: Int32 = 1
            _ = setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &yes, socklen_t(MemoryLayout<Int32>.size))
            var patience = timeval(tv_sec: HTTP.answerTimeout, tv_usec: 0)
            _ = setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &patience, socklen_t(MemoryLayout<timeval>.size))

            let deadline = ProcessInfo.processInfo.systemUptime + requestTimeout
            var buffer = Data()
            var eof = false
            var chunk = [UInt8](repeating: 0, count: 16_384)
            let validHead: ValidHead

            // Phase 1: read and validate the head (rules 1-14) before reading the body.
            while true {
                switch HTTP.inspectHead(buffer, port: port, token: token, complete: eof) {
                case .refused(let answer, let why):
                    recordRefusal(why)
                    sendAndDrainError(fd: fd, answer: answer)
                    return
                case .valid(let parsed):
                    validHead = parsed
                case .needMore:
                    if eof { return }
                    guard let got = readChunk(fd: fd, into: &chunk, deadline: deadline) else { return }
                    if got == 0 {
                        if buffer.isEmpty { return }
                        eof = true
                    } else {
                        buffer.append(contentsOf: chunk[0..<got])
                    }
                    continue
                }
                break
            }

            // Phase 2: read until Content-Length body bytes are buffered (within the same 10 s deadline).
            let targetBytes = validHead.headEnd + validHead.contentLength
            while buffer.count < targetBytes, !eof {
                let needed = min(chunk.count, targetBytes - buffer.count)
                guard let got = readChunk(fd: fd, into: &chunk, limit: needed, deadline: deadline) else { return }
                if got == 0 {
                    eof = true
                } else {
                    buffer.append(contentsOf: chunk[0..<got])
                }
            }

            // Phase 3: validate body & protocol version (rules 15-17), then answer or dispatch.
            let outcome = evaluate(HTTP.inspectBody(buffer, head: validHead), gone: { Server.peerClosed(fd) })
            guard let answer = outcome.answer else { return }
            if outcome.drain {
                sendAndDrainError(fd: fd, answer: answer)
            } else {
                _ = writeAll(fd: fd, data: answer.serialized())
            }
        }

        /// Turn a parsed `Decision` into the HTTP answer to send (recording any
        /// refusal and queuing engine calls one at a time in arrival order).
        ///
        /// `gone` says whether the client has closed its side. A request that had to
        /// wait and whose client left meanwhile is not run: a host that gave up on a
        /// click will send it again, and it must not happen twice.
        func evaluate(_ decision: Decision, gone: () -> Bool = { false }) -> (answer: Answer?, drain: Bool) {
            switch decision {
            case .refused(let answer, let why):
                recordRefusal(why)
                return (answer, true)
            case .accepted(let answer):
                return (answer, false)
            case .dispatch(_, let id, let method, let params):
                switch acquireEngineTurn() {
                case .stopping:
                    return (nil, false)
                case .overloaded:
                    return (Answer.error(503, extraHeaders: [("Retry-After", "1")]), true)
                case .acquired(let waited):
                    defer { releaseEngineTurn() }
                    if waited, gone() { return (nil, false) }
                    do {
                        try service.refreshPolicy(screenshots: screenshots)
                        service.policyError = nil
                    } catch {
                        service.policyError = (error as? EngineError)?.message ?? error.localizedDescription
                    }
                    let response = MCP.response(id: id, method: method, params: params, service: service)
                    return (Answer.make(status: 200, body: JSON.dumps(response)), false)
                }
            }
        }

        // MARK: engine queue and idle management

        private enum TurnOutcome { case acquired(waited: Bool), overloaded, stopping }

        private func acquireEngineTurn() -> TurnOutcome {
            engineLock.lock()
            if stopping {
                engineLock.unlock()
                return .stopping
            }
            if !engineActive {
                engineActive = true
                idleReleased = false
                engineLock.unlock()
                return .acquired(waited: false)
            }
            guard waiters.count < maxWaiting else {
                engineLock.unlock()
                return .overloaded
            }
            let waiter = Waiter()
            waiters.append(waiter)
            engineLock.unlock()

            waiter.turn.wait()
            engineLock.lock()
            guard waiter.granted else {
                // Woken by stop(): the turn is still whoever's it was, not ours to give back.
                engineLock.unlock()
                return .stopping
            }
            if stopping {
                engineLock.unlock()
                releaseEngineTurn()
                return .stopping
            }
            idleReleased = false
            engineLock.unlock()
            return .acquired(waited: true)
        }

        private func releaseEngineTurn() {
            engineLock.lock()
            lastEngineTime = ProcessInfo.processInfo.systemUptime
            if !waiters.isEmpty {
                let next = waiters.removeFirst()
                next.granted = true
                engineLock.unlock()
                next.turn.signal()
            } else {
                engineActive = false
                engineLock.broadcast()
                engineLock.unlock()
            }
        }

        func releaseIdleEngineIfNeeded() {
            guard idle > 0 else { return }
            engineLock.lock()
            guard !stopping, !engineActive, waiters.isEmpty, !idleReleased,
                  ProcessInfo.processInfo.systemUptime - lastEngineTime >= Double(idle) else {
                engineLock.unlock()
                return
            }
            engineActive = true
            idleReleased = true
            engineLock.unlock()

            service.shutdown()

            engineLock.lock()
            if !waiters.isEmpty {
                idleReleased = false
                let next = waiters.removeFirst()
                next.granted = true
                engineLock.unlock()
                next.turn.signal()
            } else {
                engineActive = false
                engineLock.broadcast()
                engineLock.unlock()
            }
        }

        private func shutDownEngine() {
            let graceEnd = Date().addingTimeInterval(2)
            engineLock.lock()
            while engineActive, Date() < graceEnd {
                _ = engineLock.wait(until: graceEnd)
            }
            let stillActive = engineActive
            engineLock.unlock()
            if stillActive {
                service.abandon()
            } else {
                service.shutdown()
            }
        }

        // MARK: socket I/O, audit and log helpers

        /// Whether the other end has closed (or the connection is broken). Bytes still
        /// to be read say nothing either way and count as still there.
        static func peerClosed(_ fd: Int32) -> Bool {
            var fds = [pollfd(fd: fd, events: Int16(POLLIN), revents: 0)]
            guard poll(&fds, 1, 0) > 0 else { return false }
            if fds[0].revents & Int16(POLLERR | POLLNVAL) != 0 { return true }
            var byte: UInt8 = 0
            return recv(fd, &byte, 1, MSG_PEEK | MSG_DONTWAIT) == 0
        }

        private func readChunk(fd: Int32, into buffer: inout [UInt8], limit: Int? = nil,
                               deadline: TimeInterval) -> Int? {
            let count = min(limit ?? buffer.count, buffer.count)
            while true {
                let remaining = deadline - ProcessInfo.processInfo.systemUptime
                if remaining <= 0 { return nil }
                let waitMs = Int32(min(max(1, Int(ceil(remaining * 1000))), 10_000))
                var fds = [pollfd(fd: fd, events: Int16(POLLIN), revents: 0)]
                if wakeRead >= 0 {
                    fds.append(pollfd(fd: wakeRead, events: Int16(POLLIN), revents: 0))
                }
                let ready = poll(&fds, nfds_t(fds.count), waitMs)
                if ready < 0 {
                    if errno == EINTR { continue }
                    return nil
                }
                if ready == 0 { return nil }
                if fds.count > 1, (fds[1].revents & Int16(POLLIN)) != 0 { return nil }
                let got = read(fd, &buffer, count)
                if got < 0 {
                    if errno == EINTR { continue }
                    return nil
                }
                return got
            }
        }

        private func writeAll(fd: Int32, data: Data) -> Bool {
            let bytes = [UInt8](data)
            var sent = 0
            while sent < bytes.count {
                let wrote = bytes.withUnsafeBytes { write(fd, $0.baseAddress! + sent, bytes.count - sent) }
                if wrote <= 0 {
                    if wrote < 0, errno == EINTR { continue }
                    return false
                }
                sent += wrote
            }
            return true
        }

        private func sendAndDrainError(fd: Int32, answer: Answer) {
            guard writeAll(fd: fd, data: answer.serialized()) else { return }
            _ = Darwin.shutdown(fd, SHUT_WR)
            let deadline = ProcessInfo.processInfo.systemUptime + errorDrainSeconds
            var drained = 0
            var discard = [UInt8](repeating: 0, count: 8192)
            while drained < HTTP.errorDrainMaxBytes {
                let remaining = deadline - ProcessInfo.processInfo.systemUptime
                if remaining <= 0 { break }
                let waitMs = Int32(min(max(1, Int(ceil(remaining * 1000))), 1000))
                var fds = [pollfd(fd: fd, events: Int16(POLLIN), revents: 0)]
                if wakeRead >= 0 {
                    fds.append(pollfd(fd: wakeRead, events: Int16(POLLIN), revents: 0))
                }
                let ready = poll(&fds, nfds_t(fds.count), waitMs)
                if ready < 0 {
                    if errno == EINTR { continue }
                    break
                }
                if ready == 0 { break }
                if fds.count > 1, (fds[1].revents & Int16(POLLIN)) != 0 { break }
                let wanted = min(discard.count, HTTP.errorDrainMaxBytes - drained)
                let got = read(fd, &discard, wanted)
                if got < 0 {
                    if errno == EINTR { continue }
                    break
                }
                if got == 0 { break }
                drained += got
            }
        }

        private func recordRefusal(_ why: String) {
            throttle.record(why, policy: (try? Policy.load()) ?? Policy())
        }

        private func emitLog(_ message: String) { log(message) }
    }
}
