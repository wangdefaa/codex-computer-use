import Foundation

/// Where the HTTP listener is and what its token may be, in `cua --selftest`: the
/// address it binds, the `Host` a request must then carry, a token of the user's own,
/// and replacing the token. Local: one loopback socket, no `launchctl`, no real HOME,
/// and never a listener that anything but this Mac could reach.
extension SelfTest {
    static func httpPlace(_ scratch: String) {
        httpBindWords()
        httpHostOfTheConnection()
        httpEveryAddressHeld()
        httpOwnToken(scratch)
        httpPlaceInTheAgent(scratch)
        httpTokenReplaced(scratch)
        httpPlaceCommandLine()
    }

    private static let port = 47_318
    private static let hexToken = Array("0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef".utf8)
    private static let body = #"{"jsonrpc":"2.0","id":1,"method":"ping"}"#

    private static func request(host: String, token: [UInt8] = hexToken) -> Data {
        Data(("POST /mcp HTTP/1.1\r\nHost: \(host)\r\nAuthorization: Bearer \(String(decoding: token, as: UTF8.self))\r\n"
            + "Content-Length: \(body.utf8.count)\r\nContent-Type: application/json\r\n\r\n\(body)").utf8)
    }

    /// The status a request is refused with, or 0 when it is let in.
    private static func refusal(host: String, at address: String, token: [UInt8] = hexToken,
                                held: [UInt8] = hexToken) -> Int {
        if case .refused(let answer, _) = HTTP.decide(request(host: host, token: token), address: address,
                                                      port: port, token: held) {
            return answer.status
        }
        return 0
    }

    // MARK: the address, as words

    private static func httpBindWords() {
        let taken = ["127.0.0.1", "0.0.0.0", "192.168.1.20", "10.0.0.1", "255.255.255.255", "100.64.0.7"]
        let refused = ["", "localhost", "::1", "[::1]", "1.2.3", "1.2.3.4.5", "256.1.1.1", "01.2.3.4", "1.2.3.04",
                       "1.2.3.4 ", " 1.2.3.4", "1.2.3.-4", "1..3.4", "1.2.3.", ".1.2.3", "1.2.3.4\n", "0x7f.0.0.1",
                       "127.1", "1.2.3.4:80", "１.2.3.4", "1.2.3.٤", "1.2.3.4/24", "example.com", "1234.1.1.1"]
        check("a listening address is four plain decimal numbers: no name, no IPv6, no other way to write one",
              taken.allSatisfy { HTTP.parseBind($0) == $0 } && refused.allSatisfy { HTTP.parseBind($0) == nil },
              "\(taken.filter { HTTP.parseBind($0) == nil }) \(refused.filter { HTTP.parseBind($0) != nil })")

        let none: [String: String] = [:]
        check("the address is --bind, else CUA_HTTP_BIND, else the installed agent's, else 127.0.0.1",
              HTTP.resolveBind("10.0.0.1", installed: "10.0.0.2", environment: ["CUA_HTTP_BIND": "10.0.0.3"]).0 == "10.0.0.1"
                && HTTP.resolveBind(nil, installed: "10.0.0.2", environment: ["CUA_HTTP_BIND": "10.0.0.3"]).0 == "10.0.0.3"
                && HTTP.resolveBind(nil, installed: "10.0.0.2", environment: none).0 == "10.0.0.2"
                && HTTP.resolveBind(nil, environment: none).0 == "127.0.0.1"
                && HTTP.resolveBind(nil, installed: "nonsense", environment: none).0 == "127.0.0.1"
                && HTTP.resolveBind("localhost", environment: none).0 == nil
                && HTTP.resolveBind("localhost", environment: none).1?.contains("--bind") == true
                && HTTP.resolveBind(nil, environment: ["CUA_HTTP_BIND": "::1"]).0 == nil
                && HTTP.resolveBind(nil, environment: ["CUA_HTTP_BIND": "::1"]).1?.contains("CUA_HTTP_BIND") == true
                && HTTP.resolveBind(nil, installed: "10.0.0.2", environment: ["CUA_HTTP_BIND": ""]).0 == "10.0.0.2")
        check("the port is --port, else CUA_HTTP_PORT, else the installed agent's, else 47318",
              HTTP.resolvePort("48000", installed: 48_002, environment: ["CUA_HTTP_PORT": "48001"]).0 == 48_000
                && HTTP.resolvePort(nil, installed: 48_002, environment: ["CUA_HTTP_PORT": "48001"]).0 == 48_001
                && HTTP.resolvePort(nil, installed: 48_002, environment: none).0 == 48_002
                && HTTP.resolvePort(nil, installed: 80, environment: none).0 == 47_318
                && HTTP.resolvePort(nil, environment: none).0 == 47_318)
        check("an address is this Mac's alone when it begins 127., and the URL of a listener on every address is 127.0.0.1's",
              HTTP.isLoopback("127.0.0.1") && HTTP.isLoopback("127.9.9.9") && !HTTP.isLoopback("0.0.0.0")
                && !HTTP.isLoopback("192.168.1.20") && !HTTP.isLoopback("12.7.0.1")
                && HTTP.url(port: 47_318) == "http://127.0.0.1:47318/mcp"
                && HTTP.url(bind: "192.168.1.20", port: 48_000) == "http://192.168.1.20:48000/mcp"
                && HTTP.url(bind: "0.0.0.0", port: 48_000) == "http://127.0.0.1:48000/mcp")
    }

    // MARK: rule 5 with a listener that is somewhere else

    private static func httpHostOfTheConnection() {
        let lan = "192.168.1.20"
        check("rule 5: Host is the address the connection came in on and the port, digit for digit",
              refusal(host: "\(lan):\(port)", at: lan) == 0
                && refusal(host: "127.0.0.1:\(port)", at: lan) == 403
                && refusal(host: "localhost:\(port)", at: lan) == 403
                && refusal(host: "\(lan):\(port + 1)", at: lan) == 403
                && refusal(host: lan, at: lan) == 403
                && refusal(host: "192.168.1.2:\(port)", at: lan) == 403
                && refusal(host: "192.168.01.20:\(port)", at: lan) == 403
                && refusal(host: "\(lan).:\(port)", at: lan) == 403
                && refusal(host: "mac.local:\(port)", at: lan) == 403
                && refusal(host: "evil.example:\(port)", at: lan) == 403
                && refusal(host: "\(lan):\(port)", at: "127.0.0.1") == 403
                && refusal(host: "127.0.0.1:\(port)", at: "127.0.0.1") == 0)
        // A connection whose end could not be read, or anything that is not an address:
        // no Host passes, the one that repeats it included.
        check("rule 5: with no address to hold a request to, every Host is refused",
              ["0.0.0.0", "", "localhost", "evil.example", "::1", "192.168.1"].allSatisfy { unknown in
                  [unknown, "127.0.0.1", lan, "localhost"].allSatisfy { refusal(host: "\($0):\(port)", at: unknown) == 403 }
              })
        check("rule 5 still comes before the token and after a missing Host, wherever the listener is",
              refusal(host: "evil.example:\(port)", at: lan, token: Array("wrong-token-wrong".utf8)) == 403
                && refusal(host: "\(lan):\(port)", at: lan, token: Array("wrong-token-wrong".utf8)) == 401)

        // The same over a real connection, on the loopback only: a listener told it is
        // on every address reads where each client reached it.
        guard let service = try? Service(oneShot: true),
              let listener = try? HTTP.Server.bindListener(bind: "127.0.0.1", port: 0) else {
            check("a loopback listener opens for the Host check", false)
            return
        }
        defer { Darwin.close(listener) }
        var bound = sockaddr_in()
        var length = socklen_t(MemoryLayout<sockaddr_in>.size)
        _ = withUnsafeMutablePointer(to: &bound) { pointer in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) { getsockname(listener, $0, &length) }
        }
        let real = Int(UInt16(bigEndian: bound.sin_port))

        /// One request to a server that believes it listens at `bind`; the status line's number.
        func served(bind: String, host: String) -> (status: Int, address: String) {
            let client = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP)
            defer { Darwin.close(client) }
            var target = bound
            let connected = withUnsafePointer(to: &target) { pointer in
                pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                    connect(client, $0, socklen_t(MemoryLayout<sockaddr_in>.size))
                }
            }
            let accepted = accept(listener, nil, nil)
            guard connected == 0, accepted >= 0 else { return (-1, "") }
            let address = HTTP.Server.localAddress(of: accepted, bind: bind)
            let raw = [UInt8](Data(("POST /mcp HTTP/1.1\r\nHost: \(host)\r\nAuthorization: Bearer "
                + "\(String(decoding: hexToken, as: UTF8.self))\r\nContent-Length: \(body.utf8.count)\r\n"
                + "Content-Type: application/json\r\n\r\n\(body)").utf8))
            _ = raw.withUnsafeBytes { write(client, $0.baseAddress!, raw.count) }
            shutdown(client, SHUT_WR)
            let server = HTTP.Server(port: real, bind: bind, token: hexToken, service: service, idle: 0,
                                     errorDrainSeconds: 0.05, log: { _ in })
            server.serveConnection(fd: accepted)
            Darwin.close(accepted)
            var answer = [UInt8]()
            var chunk = [UInt8](repeating: 0, count: 4096)
            while true {
                let got = read(client, &chunk, chunk.count)
                if got <= 0 { break }
                answer.append(contentsOf: chunk[0..<got])
            }
            let line = String(decoding: answer.prefix(12), as: UTF8.self)
            return (Int(line.dropFirst(9).prefix(3)) ?? -1, address)
        }

        let wideRight = served(bind: "0.0.0.0", host: "127.0.0.1:\(real)")
        let wideWrong = served(bind: "0.0.0.0", host: "10.9.8.7:\(real)")
        let wideName = served(bind: "0.0.0.0", host: "localhost:\(real)")
        let fixedRight = served(bind: "10.9.8.7", host: "10.9.8.7:\(real)")
        let fixedWrong = served(bind: "10.9.8.7", host: "127.0.0.1:\(real)")
        var ends: [Int32] = [-1, -1]
        _ = socketpair(AF_UNIX, SOCK_STREAM, 0, &ends)
        let unread = HTTP.Server.localAddress(of: ends[0], bind: "0.0.0.0")
        ends.forEach { Darwin.close($0) }
        check("a listener on every address holds each request to the address its connection reached; one with an address of its own, to that",
              wideRight.status == 200 && wideRight.address == "127.0.0.1"
                && wideWrong.status == 403 && wideName.status == 403
                && fixedRight.status == 200 && fixedRight.address == "10.9.8.7" && fixedWrong.status == 403
                && unread == "0.0.0.0" && HTTP.Server.localAddress(of: -1, bind: "0.0.0.0") == "0.0.0.0",
              "\(wideRight) \(wideWrong) \(wideName) \(fixedRight) \(fixedWrong) \(unread)")
        check("no address but an IPv4 one is ever bound",
              ["localhost", "::1", "", "1.2.3"].allSatisfy { (try? HTTP.Server.bindListener(bind: $0, port: 0)) == nil })
    }

    // MARK: a token of the user's own

    private static func httpOwnToken(_ scratch: String) {
        func problem(_ text: String) -> String? { HTTP.tokenProblem(Array(text.utf8)) }
        let shortest = String(repeating: "a", count: 16), longest = String(repeating: "Z", count: 256)
        let good = [shortest, longest, "Abc-._~+/0123456789", "c2VjcmV0LXRva2VuLTEyMzQ1Ng==", "abcdefghijklmnop=",
                    String(decoding: hexToken, as: UTF8.self)]
        let bad = ["", String(repeating: "a", count: 15), String(repeating: "a", count: 257), "has a space in it 1",
                   "tab\tinside-the-token", "quote\"inside-the-tok", "non-ascii-é-token-xx", "equals=inside-token-",
                   "================", "newline\ninside-token", "comma,inside-token--", "colon:inside-token--",
                   "back\\slash-token----", "nul\u{0}inside-token---", "percent%20token-----"]
        check("a token is 16 to 256 letters, digits and - . _ ~ + /, with = at its end at most",
              good.allSatisfy { problem($0) == nil } && bad.allSatisfy { problem($0) != nil }
                && bad.allSatisfy { text in text.count < 8 || !(problem(text) ?? "").contains(text) },
              "\(good.filter { problem($0) != nil }.count) good refused, \(bad.filter { problem($0) == nil }) bad taken")

        let own = Array("Correct-Horse.Battery~Staple+42/".utf8)
        var first = own; first[0] ^= 1
        var last = own; last[own.count - 1] ^= 1
        check("a token of any allowed length is compared whole: a prefix, one byte more or one byte changed is not it",
              HTTP.tokenMatches(own[...], own)
                && !HTTP.tokenMatches(first[...], own) && !HTTP.tokenMatches(last[...], own)
                && !HTTP.tokenMatches(own.dropLast(), own) && !HTTP.tokenMatches((own + [0x41])[...], own)
                && !HTTP.tokenMatches([][...], own) && !HTTP.tokenMatches(hexToken[...], own)
                && !HTTP.tokenMatches(own[...], hexToken)
                // What cannot be a token matches nothing, itself included.
                && !HTTP.tokenMatches([][...], []) && !HTTP.tokenMatches(Array("short".utf8)[...], Array("short".utf8)))
        check("rule 7 with a token of the user's own: that token passes, the old one and a near miss get 401",
              refusal(host: "127.0.0.1:\(port)", at: "127.0.0.1", token: own, held: own) == 0
                && refusal(host: "127.0.0.1:\(port)", at: "127.0.0.1", token: hexToken, held: own) == 401
                && refusal(host: "127.0.0.1:\(port)", at: "127.0.0.1", token: last, held: own) == 401
                && refusal(host: "127.0.0.1:\(port)", at: "127.0.0.1", token: Array(own.dropLast()), held: own) == 401)

        // In the file: what was stored is what is read, and nothing else is accepted.
        let files = FileManager.default
        let root = scratch + "/http-own-token"
        func kept(_ text: String, mode: Int = 0o600) -> String? {
            let folder = root + "/\(UUID().uuidString)"
            try? files.createDirectory(atPath: folder, withIntermediateDirectories: true)
            _ = files.createFile(atPath: folder + "/http-token", contents: Data(text.utf8),
                                 attributes: [.posixPermissions: mode])
            return (try? HTTP.loadOrCreateToken(in: folder)).map { String(decoding: $0, as: UTF8.self) }
        }
        check("the token file holds one such line, with or without its newline",
              good.allSatisfy { kept($0) == $0 && kept($0 + "\n") == $0 }
                && bad.allSatisfy { kept($0) == nil && kept($0 + "\n") == nil }
                && kept(shortest + "\r\n") == nil && kept(shortest + "\n\n") == nil && kept("\n" + shortest) == nil
                && kept(longest + "\nmore") == nil && kept(shortest, mode: 0o644) == nil)

        let folder = root + "/stored"
        let stored = try? HTTP.storeToken(own, in: folder)
        var info = stat()
        let listed = (try? files.contentsOfDirectory(atPath: folder)) ?? []
        let mode = lstat(folder + "/http-token", &info) == 0 ? Int(info.st_mode & 0o777) : -1
        let read = try? HTTP.loadOrCreateToken(in: folder)
        // Over a link: the link is replaced, and what it pointed at is left alone.
        let elsewhere = root + "/elsewhere"
        _ = files.createFile(atPath: elsewhere, contents: Data("untouched".utf8))
        let linked = root + "/linked"
        try? files.createDirectory(atPath: linked, withIntermediateDirectories: true)
        try? files.createSymbolicLink(atPath: linked + "/http-token", withDestinationPath: elsewhere)
        let overLink = try? HTTP.storeToken(own, in: linked)
        var linkInfo = stat()
        let nowRegular = lstat(linked + "/http-token", &linkInfo) == 0 && (linkInfo.st_mode & S_IFMT) == S_IFREG
        var refusedWords = ""
        do { try HTTP.storeToken(Array("too short".utf8), in: folder) } catch {
            refusedWords = (error as? EngineError)?.message ?? "?"
        }
        check("a token is stored whole in a 0600 file put in place in one step, over a link without following it",
              stored == folder + "/http-token" && mode == 0o600 && listed == ["http-token"] && read == own
                && Files.text(folder + "/http-token") == String(decoding: own, as: UTF8.self) + "\n"
                && overLink != nil && nowRegular && Files.text(elsewhere) == "untouched"
                && !refusedWords.isEmpty && !refusedWords.contains("too short")
                && (try? HTTP.loadOrCreateToken(in: folder)) == own,
              "mode \(String(mode, radix: 8)), \(listed), \(refusedWords)")
    }

    // MARK: the place in the LaunchAgent

    /// Run `work` with HOME, the state folder and the launchctl seam pointed at
    /// `root`, every one of them put back afterwards.
    private static func isolated(_ root: String, _ work: (_ state: String, _ calls: () -> [[String]],
                                                           _ setLoaded: (Bool) -> Void) -> Void) {
        let keptStandIn = Guard.standIn, keptLaunchctl = HTTP.runLaunchctl, keptPause = HTTP.pause
        let names = ["HOME", "CUA_MCP_STATE_DIR", "CUA_MCP_POLICY", "CUA_HTTP_PORT", "CUA_HTTP_BIND"]
        let keptEnvironment = names.map { ($0, Config.environment[$0]) }
        defer {
            Guard.standIn = keptStandIn
            HTTP.runLaunchctl = keptLaunchctl
            HTTP.pause = keptPause
            for (name, value) in keptEnvironment {
                if let value { setenv(name, value, 1) } else { unsetenv(name) }
            }
        }
        let state = root + "/state"
        setenv("HOME", root + "/home", 1)
        setenv("CUA_MCP_STATE_DIR", state, 1)
        setenv("CUA_MCP_POLICY", state + "/policy.json", 1)
        unsetenv("CUA_HTTP_PORT")
        unsetenv("CUA_HTTP_BIND")
        HTTP.pause = { _ in }
        var calls: [[String]] = []
        var loaded = false
        // A job that is loaded prints until it is booted out, and again once bootstrapped.
        var present = false
        HTTP.runLaunchctl = { arguments in
            calls.append(arguments)
            switch arguments.first {
            case "print":
                return present ? Shell.Result(status: 0, out: "\tstate = running\n\tpid = 77\n", err: "")
                               : Shell.Result(status: 113, out: "", err: "Could not find service")
            case "bootout": present = false
            case "bootstrap": present = true
            default: break
            }
            return Shell.Result(status: 0, out: "", err: "")
        }
        work(state, { calls }, { now in loaded = now; present = now; calls.removeAll() })
        _ = loaded
    }

    private static func httpPlaceInTheAgent(_ scratch: String) {
        let usual = HTTP.agentPlistText(port: 48_123, environment: ["HOME": "/Users/test"])
        let named = HTTP.agentPlistText(port: 48_123, bind: "127.0.0.1", environment: ["HOME": "/Users/test"])
        let moved = HTTP.agentPlistText(port: 48_123, bind: "192.168.1.20", environment: ["HOME": "/Users/test"])
        let tail = "\t\t<string>--port</string>\n\t\t<string>48123</string>\n\t\t<string>--bind</string>\n"
        check("the agent's plist always names the address, 127.0.0.1 as well: nothing in launchd's environment can move it",
              usual == named && usual.contains(tail + "\t\t<string>127.0.0.1</string>\n\t</array>")
                && moved.contains(tail + "\t\t<string>192.168.1.20</string>\n\t</array>")
                && moved.replacingOccurrences(of: "192.168.1.20", with: "127.0.0.1") == usual)

        isolated(scratch + "/http-place") { state, calls, setLoaded in
            let before = HTTP.installedPlace()
            let wide = HTTP.installAgent(port: 49_200, bind: "0.0.0.0")
            let held = HTTP.installedPlace()
            let status = HTTP.status()
            let token = (Files.text(state + "/http-token") ?? "").trimmingCharacters(in: .newlines)
            check("an agent installed on every address says so, gives this Mac the 127.0.0.1 URL, and is found again as installed",
                  before.port == nil && before.bind == nil
                    && wide.ok && wide.answer?["bind"] as? String == "0.0.0.0" && wide.answer?["port"] as? Int == 49_200
                    && wide.answer?["url"] as? String == "http://127.0.0.1:49200/mcp"
                    && held.port == 49_200 && held.bind == "0.0.0.0"
                    && status["bind"] as? String == "0.0.0.0" && status["url"] as? String == "http://127.0.0.1:49200/mcp"
                    && token.count == 64 && !JSON.dumps(wide.answer).contains(token) && !JSON.dumps(status).contains(token),
                  "\(JSON.dumps(wide.answer)) \(JSON.dumps(status))")

            // Where it is, again: the same listener, the same token. Anywhere else: a new one.
            func stored() -> String { (Files.text(state + "/http-token") ?? "").trimmingCharacters(in: .newlines) }
            let again = HTTP.installAgent(port: 49_200, bind: "0.0.0.0")
            let kept = stored()
            let ported = HTTP.installAgent(port: 49_205, bind: "0.0.0.0")
            let first = stored()
            let fixed = HTTP.installAgent(port: 49_201, bind: "192.168.1.20")
            let second = stored()
            let fixedStatus = HTTP.status()
            let turned = HTTP.installAgent(port: 49_201, bind: "0.0.0.0")
            let third = stored()
            let plain = HTTP.installAgent(port: 49_202)
            let fourth = stored()
            let plainPlace = HTTP.installedPlace()
            let plainStatus = HTTP.status()
            let said = (Files.text(state + "/audit.jsonl") ?? "").split(separator: "\n").filter { $0.contains("\"http_token\"") }
            var info = stat()
            let mode = lstat(state + "/http-token", &info) == 0 ? Int(info.st_mode & 0o777) : -1
            check("a listener that moves, by port or by address, gets a new token; installed again where it is, it keeps its own",
                  again.ok && again.answer?["tokenReplaced"] as? Bool == false && kept == token
                    && wide.answer?["tokenReplaced"] as? Bool == false
                    && ported.ok && ported.answer?["tokenReplaced"] as? Bool == true && first != token
                    && fixed.answer?["tokenReplaced"] as? Bool == true && second != first
                    && turned.ok && turned.answer?["tokenReplaced"] as? Bool == true && third != second
                    && plain.answer?["tokenReplaced"] as? Bool == true && fourth != third
                    && [first, second, third, fourth].allSatisfy { $0.count == 64 && $0.utf8.allSatisfy(HTTP.isLowerHex) }
                    && Set([token, first, second, third, fourth]).count == 5 && mode == 0o600
                    && said.count == 4 && said.allSatisfy { $0.contains("\"moved\": true") && $0.contains("\"random\"") }
                    && ![token, first, second, third, fourth].contains(where: { said.joined().contains($0) })
                    && !JSON.dumps(fixed.answer).contains(second),
                  "\(said.count) audit lines, mode \(String(mode, radix: 8)), \(JSON.dumps(fixed.answer))")
            check("the address follows what the agent was last installed with, and an install that names none is on 127.0.0.1",
                  fixed.ok && fixed.answer?["url"] as? String == "http://192.168.1.20:49201/mcp"
                    && fixedStatus["bind"] as? String == "192.168.1.20"
                    && fixedStatus["url"] as? String == "http://192.168.1.20:49201/mcp"
                    && plain.ok && plainPlace.bind == "127.0.0.1" && plainPlace.port == 49_202
                    && plainStatus["bind"] as? String == "127.0.0.1"
                    && plainStatus["url"] as? String == "http://127.0.0.1:49202/mcp"
                    && (Files.text(HTTP.agentPlistPath()) ?? "")
                        .contains("<string>--bind</string>\n\t\t<string>127.0.0.1</string>"))
            // A plist somebody edited by hand into nonsense: the place is unknown, not guessed.
            let path = HTTP.agentPlistPath()
            let written = Files.text(path) ?? ""
            let edited = written.replacingOccurrences(of: "<string>127.0.0.1</string>", with: "<string>everywhere</string>")
            try? edited.write(toFile: path, atomically: false, encoding: .utf8)
            let nonsense = HTTP.installedPlace().bind
            // And one from before the address could be chosen, which names none.
            let older = written.replacingOccurrences(of: "\t\t<string>--bind</string>\n\t\t<string>127.0.0.1</string>\n", with: "")
            try? older.write(toFile: path, atomically: false, encoding: .utf8)
            check("an address in the plist that is not one is not taken for 127.0.0.1; a plist that names none is on 127.0.0.1",
                  edited != written && nonsense == nil
                    && HTTP.resolveBind(nil, installed: nonsense, environment: [:]).0 == "127.0.0.1"
                    && older != written && !older.contains("--bind") && HTTP.installedPlace().bind == "127.0.0.1"
                    && HTTP.installedPlace().port == 49_202)
            _ = calls
            setLoaded(false)
        }
    }

    // MARK: every address, each held

    /// Loopback only: no socket here is on 0.0.0.0 or on an address of a network.
    private static func httpEveryAddressHeld() {
        let present = ["192.168.1.20", "127.0.0.1", "192.168.1.20", "10.0.0.5", "0.0.0.0", "fe80::1", "en0"]
        let here = HTTP.Server.presentAddresses()
        check("a server on every address holds 127.0.0.1 and each address this Mac has with a socket of its own, and 0.0.0.0 after them",
              HTTP.Server.listenAddresses(bind: "0.0.0.0", present: present) == ["127.0.0.1", "192.168.1.20", "10.0.0.5", "0.0.0.0"]
                && HTTP.Server.listenAddresses(bind: "0.0.0.0", present: []) == ["127.0.0.1", "0.0.0.0"]
                && HTTP.Server.listenAddresses(bind: "192.168.1.20", present: present) == ["192.168.1.20"]
                && HTTP.Server.listenAddresses(bind: "127.0.0.1", present: present) == ["127.0.0.1"]
                && here.contains("127.0.0.1") && here.allSatisfy { HTTP.parseBind($0) != nil },
              "\(here.count) addresses here")

        func port(of fd: Int32) -> Int {
            var bound = sockaddr_in()
            var length = socklen_t(MemoryLayout<sockaddr_in>.size)
            _ = withUnsafeMutablePointer(to: &bound) { pointer in
                pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) { getsockname(fd, $0, &length) }
            }
            return Int(UInt16(bigEndian: bound.sin_port))
        }
        func refusal(_ addresses: [String], port: Int, mayBeGone: (String) -> Bool) -> String {
            do {
                for one in try HTTP.Server.hold(addresses, port: port, mayBeGone: mayBeGone) { Darwin.close(one.fd) }
                return ""
            } catch {
                return (error as? EngineError)?.message ?? "\(error)"
            }
        }
        // 192.0.2.77 is nobody's address (TEST-NET-1).
        let some = (try? HTTP.Server.hold(["127.0.0.1", "192.0.2.77"], port: 0, mayBeGone: { $0 != "127.0.0.1" })) ?? []
        defer { for one in some { Darwin.close(one.fd) } }
        let taken = some.first.map { port(of: $0.fd) } ?? 0
        let second = refusal(["127.0.0.1"], port: taken, mayBeGone: { _ in true })
        let gone = refusal(["127.0.0.1", "192.0.2.77"], port: 0, mayBeGone: { _ in false })
        check("an address that is held cannot be had again, and that is an error; one that has gone is passed over, unless it is the one that was asked for",
              some.map(\.address) == ["127.0.0.1"] && taken > 0
                && second.contains("cannot bind 127.0.0.1:\(taken)") && second.contains("in use")
                && gone.contains("cannot bind 192.0.2.77:0"),
              "held \(some.map(\.address)) second: \(second) gone: \(gone)")
    }

    // MARK: replacing the token

    private static func httpTokenReplaced(_ scratch: String) {
        let own = Array("my-own-Token.2026~with+some/length".utf8)
        let ownText = String(decoding: own, as: UTF8.self)
        isolated(scratch + "/http-replace") { state, calls, setLoaded in
            let tokenFile = state + "/http-token"
            let standIn = Guard.standIn
            Guard.standIn = nil
            let refused = HTTP.replaceToken(own)
            Guard.standIn = standIn
            check("without a stand-in the token is not replaced, and launchd is not asked anything",
                  !refused.ok && refused.detail == Guard.noStandIn && calls().isEmpty && !Config.isFile(tokenFile))

            // Nothing installed: the token is put where an install will find it.
            let early = HTTP.replaceToken(own)
            let earlyCalls = calls()
            let installed = HTTP.installAgent(port: 49_300, bind: "192.168.1.20")
            let plist = Files.text(HTTP.agentPlistPath()) ?? ""
            check("with no agent the token is stored for the install to come, which keeps it",
                  early.ok && early.answer?["restarted"] as? Bool == false && early.answer?["source"] as? String == "custom"
                    && early.answer?["tokenFile"] as? String == tokenFile && earlyCalls.isEmpty
                    && installed.ok && Files.text(tokenFile) == ownText + "\n"
                    && !JSON.dumps(early.answer).contains(ownText) && !early.detail.contains(ownText),
                  "\(JSON.dumps(early.answer)) \(earlyCalls)")

            // Loaded: replaced, and the listener started again from the plist as it is.
            setLoaded(true)
            let fresh = HTTP.replaceToken(nil)
            let freshText = (Files.text(tokenFile) ?? "").trimmingCharacters(in: .newlines)
            let verbs = calls().map { $0[0] }
            var info = stat()
            let mode = lstat(tokenFile, &info) == 0 ? Int(info.st_mode & 0o777) : -1
            check("a new random token replaces the old in a 0600 file, and a loaded listener is started again without its plist being touched",
                  fresh.ok && fresh.answer?["restarted"] as? Bool == true && fresh.answer?["source"] as? String == "random"
                    && freshText.count == 64 && freshText != ownText && freshText.utf8.allSatisfy(HTTP.isLowerHex)
                    && mode == 0o600 && verbs == ["print", "bootout", "print", "bootstrap"]
                    && Files.text(HTTP.agentPlistPath()) == plist && plist.contains("192.168.1.20")
                    && !JSON.dumps(fresh.answer).contains(freshText),
                  "\(JSON.dumps(fresh.answer)) \(verbs) mode \(String(mode, radix: 8))")

            // Installed but not loaded: replaced, nothing started.
            setLoaded(false)
            let quiet = HTTP.replaceToken(own)
            check("an agent that is not loaded is not started by a new token",
                  quiet.ok && quiet.answer?["restarted"] as? Bool == false && calls().map { $0[0] } == ["print"]
                    && Files.text(tokenFile) == ownText + "\n")

            let bad = HTTP.replaceToken(Array("short".utf8))
            check("a token that cannot be one is refused before the file is touched",
                  !bad.ok && !bad.detail.contains("short\"") && Files.text(tokenFile) == ownText + "\n"
                    && calls().map { $0[0] } == ["print"])

            // The agent keeps its state elsewhere: that is where its token goes.
            let other = scratch + "/http-replace/other-state"
            let moved = (Files.text(HTTP.agentPlistPath()) ?? "")
                .replacingOccurrences(of: "<string>\(state)</string>", with: "<string>\(other)</string>")
            try? moved.write(toFile: HTTP.agentPlistPath(), atomically: false, encoding: .utf8)
            let there = HTTP.replaceToken(nil)
            check("the token is replaced where the installed agent reads it, not where the caller would keep one",
                  there.ok && there.answer?["tokenFile"] as? String == other + "/http-token"
                    && Config.isFile(other + "/http-token") && Files.text(tokenFile) == ownText + "\n")

            let audit = Files.text(state + "/audit.jsonl") ?? ""
            let lines = audit.split(separator: "\n").filter { $0.contains("\"http_token\"") }
            check("each replacement is one audit line that says where the token came from and never what it is",
                  lines.count == 4 && lines.filter { $0.contains("\"custom\"") }.count == 2
                    && lines.filter { $0.contains("\"random\"") }.count == 2
                    && !audit.contains(ownText) && !audit.contains(freshText),
                  "\(lines.count) lines")
        }
    }

    // MARK: the command line

    private static func httpPlaceCommandLine() {
        func problem(_ arguments: [String]) -> String? {
            var options = CommandLineTool.Options()
            return CommandLineTool.parse(arguments, into: &options)
        }
        func bind(_ arguments: [String]) -> String? {
            var options = CommandLineTool.Options()
            _ = CommandLineTool.parse(arguments, into: &options)
            return options.bind
        }
        check("--bind takes an IPv4 address and goes with --http or --install-http only",
              problem(["--http", "--bind", "0.0.0.0"]) == nil && bind(["--http", "--bind", "0.0.0.0"]) == "0.0.0.0"
                && problem(["--install-http", "--bind=192.168.1.20", "--port", "48000"]) == nil
                && bind(["--install-http", "--bind=192.168.1.20"]) == "192.168.1.20"
                && problem(["--http", "--bind"]) != nil
                && problem(["--http", "--bind", "localhost"]) != nil
                && problem(["--http", "--bind", "::1"]) != nil
                && problem(["--http", "--bind", "1.2.3.4:80"]) != nil
                && problem(["--bind", "127.0.0.1"]) != nil
                && problem(["--remove-http", "--bind", "127.0.0.1"]) != nil
                && problem(["--http-status", "--bind", "127.0.0.1"]) != nil
                && problem(["--set-http-token", "--bind", "127.0.0.1"]) != nil)
        check("the token commands take no value: a token is never an argument",
              problem(["--set-http-token"]) == nil && problem(["--new-http-token"]) == nil
                && problem(["--set-http-token=secret-secret-secret"]) != nil
                && problem(["--new-http-token=1"]) != nil
                && problem(["--set-http-token", "secret-secret-secret"]) != nil)
        let base = ["CUA_MCP_POLICY": "/a", "CODEX_HOME": "/b"]
        check("CUA_HTTP_BIND does not split the CLI daemon's settings digest",
              Daemon.settings(base) == Daemon.settings(base.merging(["CUA_HTTP_BIND": "0.0.0.0"]) { $1 }))
    }
}
