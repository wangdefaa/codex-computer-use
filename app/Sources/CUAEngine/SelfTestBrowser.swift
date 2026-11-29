import Foundation

/// The browser side, checked without a browser: the hosts are a text in place of what
/// `lsof` prints and files in the scratch folder, the plugin is a folder under a home
/// of the test's own, and the kernel and the browser answer from lists.
extension SelfTest {
    static func browser(_ scratch: String) {
        let seams = (Browser.lsof, Browser.socketDirectory, HostClient.startKernel, HostClient.sleep,
                     HostClient.clock, HostClient.identifier)
        let home = getenv("HOME").map { String(cString: $0) }
        defer {
            (Browser.lsof, Browser.socketDirectory, HostClient.startKernel, HostClient.sleep, HostClient.clock,
             HostClient.identifier) = seams
            if let home { setenv("HOME", home, 1) } else { unsetenv("HOME") }
            DebugDump.noDialog()
            try? FileManager.default.removeItem(atPath: Config.approvalsPath())
            try? FileManager.default.removeItem(atPath: Config.policyPath())
            try? FileManager.default.removeItem(atPath: ApprovalLock.path)
        }
        // Until a check hands over a list to answer from there is no host to find and no
        // kernel to start, and the plugin is looked for under a home of this test's own.
        Browser.lsof = { "" }
        Browser.socketDirectory = scratch + "/no-hosts"
        HostClient.startKernel = { _ in throw EngineError.runtime("no kernel is started from a test") }
        setenv("HOME", scratch + "/home", 1)
        try? FileManager.default.createDirectory(atPath: scratch + "/home", withIntermediateDirectories: true)

        browserTexts(scratch)
        browserPlugin()
        let (folder, printed) = browserHosts(scratch)
        browserReplies()
        browserSites()
        browserPolicy(scratch)
        browserAsking(scratch)
        browserClient(folder, printed)
        do { try browserTools(scratch) } catch { check("the browser tools can be run against a list", false, "\(error)") }
    }

    private static func records(_ path: String) -> [String] {
        (Files.text(path) ?? "").split(separator: "\n").compactMap { JSON.object(String($0)) }.map { record in
            var record = record
            record["ts"] = nil
            return JSON.dumps(record)
        }
    }

    private static func put(_ path: String, _ text: String = "#!/bin/sh\n") {
        try? FileManager.default.createDirectory(atPath: PosixPath.dirname(path), withIntermediateDirectories: true)
        try? text.write(toFile: path, atomically: true, encoding: .utf8)
    }

    // MARK: texts and paths, as Python reads them

    private static func browserTexts(_ scratch: String) {
        let lines = [PythonText.lines("a\r\nb\u{2028}c\n"), PythonText.lines(""), PythonText.lines("\n\nx")]
        let allPySpaces = [0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x1C, 0x1D, 0x1E, 0x1F, 0x20, 0x85, 0xA0, 0x1680,
                           0x2000, 0x2001, 0x2002, 0x2003, 0x2004, 0x2005, 0x2006, 0x2007, 0x2008, 0x2009, 0x200A,
                           0x2028, 0x2029, 0x202F, 0x205F, 0x3000].compactMap { Unicode.Scalar($0).map(String.init) }
        let keptMarks = ["\u{FEFF}", "\u{00AD}", "\u{200B}", "\u{200D}", "\u{0301}"]
        let jsonFeff = JSON.parse("[\"\\ufeffhttps://a.example/\"]") as? [String]
        check("a text is trimmed and split into lines the way Python does it",
              PythonText.strip("\u{3000}\u{1F} a b\u{A0}\r\n") == "a b"
                && allPySpaces.allSatisfy { PythonText.strip($0 + "a" + $0) == "a" }
                && keptMarks.allSatisfy { PythonText.equals(PythonText.strip($0 + "a" + $0), $0 + "a" + $0) }
                && jsonFeff.map { $0.count == 1 && PythonText.equals($0[0], "\u{FEFF}https://a.example/") } == true
                && lines == [["a", "b", "c"], [], ["", "", "x"]], "\(lines)")
        let lowered = ["ΟΔΟΣ", "ΟΔΟΣ.Example", "Σ", "İ", "GitHub"].map(PythonText.lower)
        check("a capital sigma is lowered by where it stands, as Python lowers it",
              lowered.map { Array($0.unicodeScalars) }
                == ["οδος", "οδοσ.example", "σ", "i\u{307}", "github"].map { Array($0.unicodeScalars) },
              lowered.joined(separator: " "))
        let quoted = ["a", "it's", "\"it's\"", "\n\u{7F}é\u{2028}\\"].map { PythonText.repr($0) }
        let plain = [PythonText.repr(nil), PythonText.repr(true), PythonText.repr([1, "x", NSNull()] as [Any]),
                     PythonText.str("it's"), PythonText.str(5), PythonText.str(1.5), PythonText.str(3.0), PythonText.str(nil)]
        check("a value is written out as Python's repr and str write it",
              quoted == ["'a'", "\"it's\"", "'\"it\\'s\"'", "'\\n\\x7fé\\u2028\\\\'"]
                && plain == ["None", "True", "[1, 'x', None]", "it's", "5", "1.5", "3.0", "None"],
              (quoted + plain).joined(separator: " "))
        let tidied = [PosixPath.normalized("//a/./b/../c/"), PosixPath.normalized("///a//b"), PosixPath.normalized("a/../.."),
                      PosixPath.normalized(""), PosixPath.dirname("/a"), PosixPath.dirname("a"),
                      PosixPath.basename("/a/b.sock"), PosixPath.join("/a/", "b"), PosixPath.join("/a", "/b")]
        check("a path is taken apart and tidied the way os.path does it",
              tidied == ["//a/c", "/a/b", "..", ".", "/", "", "b.sock", "/a/b", "/b"] && PosixPath.split("/a/b/") == ("/a/b", ""),
              tidied.joined(separator: " "))

        let files = FileManager.default, folder = scratch + "/paths"
        try? files.createDirectory(atPath: folder + "/Real/inner", withIntermediateDirectories: true)
        try? files.createSymbolicLink(atPath: folder + "/link", withDestinationPath: "Real/inner")
        try? files.createSymbolicLink(atPath: folder + "/one", withDestinationPath: "two")
        try? files.createSymbolicLink(atPath: folder + "/two", withDestinationPath: "one")
        var resolved = folder
        if let pointer = realpath(folder, nil) {
            resolved = String(cString: pointer)
            free(pointer)
        }
        let followed = PosixPath.real(folder + "/link/../inner/./x")
        check("links in a path are followed, the spelling of a name is left as it came, and a circle of links ends",
              followed == resolved + "/Real/inner/x" && PosixPath.real(folder + "/REAL") == resolved + "/REAL"
                && PosixPath.real(folder + "/one/x").hasSuffix("/x"), followed)
    }

    // MARK: the plugin

    private static func browserPlugin() {
        let files = FileManager.default, home = Config.home
        let cache = home + "/.codex/plugins/cache/openai/chrome"
        let host = "/extension-host/macos/arm64/ChatGPT for Chrome"
        var asked = 0
        Browser.lsof = { asked += 1; return "" }
        let none = Browser.report()
        check("with no plugin there is none to report, and no host is looked for",
              Browser.pluginPaths() == nil && none["browserPlugin"] as? String == "(not installed)"
                && none["browserPluginVersion"] is NSNull && none["browserHosts"] as? Int == 0
                && (none["browserApps"] as? [String])?.isEmpty == true && asked == 0, JSON.dumps(none))
        Browser.lsof = { "" }

        put(cache + "/26.0901" + host)
        put(cache + "/26.1120" + host)
        put(home + "/.codex/plugins/cache/.hidden/chrome/99.0" + host)
        put(home + "/.codex/plugins/cache/openai/notchrome/99.0" + host)
        try? files.createDirectory(atPath: cache + "/27.0000/extension-host/macos/arm64/a folder",
                                   withIntermediateDirectories: true)
        let cached = Browser.pluginPaths()
        check("in the plugin cache the highest version that has a host binary is the plugin",
              cached?.version == "26.1120" && cached?.source == PosixPath.real(cache + "/26.1120")
                && cached?.host == PosixPath.real(cache + "/26.1120" + host), cached?.source ?? "(none)")

        try? files.createSymbolicLink(atPath: home + "/linked", withDestinationPath: cache + "/26.0901")
        let entries: [Any] = [
            "not an entry",
            ["updatedAt": "2026-05-01", "paths": ["extensionHostPath": cache + "/gone" + host]],
            ["updatedAt": "2026-04-01",
             "paths": ["extensionHostPath": "~/linked/./extension-host/macos/../macos/arm64/ChatGPT for Chrome"]],
            ["updatedAt": "2026-03-01", "paths": ["extensionHostPath": cache + "/26.1120" + host]],
            ["updatedAt": "2026-06-01"],
        ]
        put(Browser.registry, JSON.dumps(["entries": entries]))
        let registered = Browser.pluginPaths()
        check("the registry's newest entry whose host is there comes first, read through a link and from under ~",
              registered?.version == "26.0901" && registered?.source == PosixPath.real(cache + "/26.0901"),
              registered?.source ?? "(none)")
        put(Browser.registry, "{ not json")
        check("a registry that cannot be read leaves the cache", Browser.pluginPaths()?.version == "26.1120")
    }

    // MARK: the hosts that are running

    /// (a folder of sockets, what `lsof` would print about it): two of the sockets are
    /// held by a host, which is this process.
    private static func browserHosts(_ scratch: String) -> (String, String) {
        let folder = scratch + "/sockets", me = String(getpid())
        for (age, name) in ["old.sock", "new.sock", "other.sock", "stale.sock", "notes.txt"].enumerated() {
            put(folder + "/" + name, "")
            let moment = timeval(tv_sec: 1_700_000_000 + age * 10, tv_usec: 0)
            _ = utimes(folder + "/" + name, [moment, moment])
        }
        let printed = [
            "p1", "claunchd", "n/private/var/run/syslog", "n->0x1b2c3d4e5f",
            "p\(me)", "cChatGPT for Chrome", "n\(folder)/old.sock", "n\(folder)/new.sock", "n\(folder)/notes.txt",
            "p77", "cnode", "n\(folder)/other.sock", "n\(scratch)/elsewhere/x.sock",
            "p88", "n\(folder)/nameless.sock",
            "p99", "ccodex-chrome-native-HOST", "n\(folder)/gone.sock",
        ].joined(separator: "\n") + "\n"
        Browser.lsof = { printed }
        defer { Browser.lsof = { "" } }

        let holders = Browser.socketHolders(folder + "//")
        check("who holds which socket is read from what lsof prints, for the one folder",
              holders.count == 6 && holders[folder + "/old.sock"]?.pid == me
                && holders[folder + "/other.sock"]?.command == "node" && holders[folder + "/nameless.sock"]?.pid == "88"
                && holders[folder + "/nameless.sock"]?.command == nil, holders.keys.sorted().joined(separator: " "))
        check("an extension host is known by its name, in any case",
              Browser.isHost("ChatGPT for Chrome") && Browser.isHost("CODEX-CHROME-NATIVE-HOST")
                && Browser.isHost("an extension-host of some kind")
                && Browser.isHost("extension-host\u{0301}") && Browser.isHost("extension-host\u{200D}")
                && Browser.isHost("ChatGPT for Chrome\u{0301}")
                && !Browser.isHost("node") && !Browser.isHost("")
                && !Browser.isHost(nil))
        let running = Browser.hostSockets(folder)
        check("a host is a socket file a host process holds: newest first, leftovers and other programs left out",
              running == [folder + "/new.sock", folder + "/old.sock"], running.joined(separator: " "))
        let missing = Browser.hostSockets(scratch + "/missing")
        Browser.lsof = { nil }
        check("where lsof cannot be asked, or the folder is not there, no host is running",
              missing.isEmpty && Browser.hostSockets(folder).isEmpty)
        Browser.lsof = { printed }

        let apps = [Browser.app(in: "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
                    Browser.app(in: "/Users/x/Applications/ego lite.app/Contents/Frameworks/Helper.app/x"),
                    Browser.app(in: "/usr/bin/python3")]
        check("the browser behind a host is the app that started the host",
              Browser.parent(of: getpid()) == getppid() && Browser.program(of: getpid()).map(PosixPath.isFile) == true
                && apps == ["Google Chrome", "ego lite", nil] && Browser.parentApp("no pid") == nil
                && Browser.parentApp(nil) == nil
                && Browser.connectedBrowsers(folder) == [Browser.parentApp(me), Browser.parentApp(me)])
        Browser.socketDirectory = folder
        let report = Browser.report()
        Browser.socketDirectory = scratch + "/no-hosts"
        check("the status report names the plugin and counts the hosts that are running",
              report["browserHosts"] as? Int == 2 && report["browserPluginVersion"] as? String == "26.1120"
                && report["browserApps"] is [String]
                && report.keys.sorted() == ["browserApps", "browserHosts", "browserPlugin", "browserPluginVersion"],
              JSON.dumps(report))
        return (folder, printed)
    }

    // MARK: what a host says, and what it is told

    private static func browserReplies() {
        let moved = ["not connected to an extension host", "Timed out waiting for getUserTabs", "the host CLOSED THE CONNECTION",
                     "socket closed before response"]
        check("an error that means the host moved is told from one that means no (and not HOST_HINT)",
              moved.allSatisfy(Browser.flapping) && !Browser.flapping(Browser.hostHint)
                && !Browser.flapping("claimUserTab: No tab with id: 5") && !Browser.flapping(""))

        func id(_ value: Any?) -> String { "\(Browser.tabID(value))" }
        let ids = [id("12"), id(" 15 "), id("-3"), id("007"), id(12), id("abc"), id(""), id(3.0), id(nil),
                   id("99999999999999999999"), id("--5")]
        check("a tab's id is a number wherever it can be read as one",
              ids == ["number(12)", "number(15)", "number(-3)", "number(7)", "number(12)", "text(\"abc\")", "text(\"\")",
                      "text(\"3.0\")", "text(\"None\")", "text(\"99999999999999999999\")",
                      "text(\"--5\")"], ids.joined(separator: " "))

        func reply(_ text: String?) -> String { JSON.dumps(Browser.jsonReply(text)) }
        let replies = [reply("Warning: x was declared with const\n  {\"result\": [1]}\ntrailing"),
                       reply("{ not json\n[1, \"a\"]"), reply("{\"a\": \"}\"} and more {"), reply("no json"),
                       reply("7\nnull\n\"text\""), reply(nil), reply("")]
        check("the kernel's answer is read from the first line that starts a JSON document",
              replies == ["{\"result\": [1]}", "[1, \"a\"]", "{\"a\": \"}\"}", "null", "null", "null", "null"],
              replies.joined(separator: " "))
        let cut = Browser.parse("{\"text\": \"a\\ud83d\", \"whole\": \"\\ud83d\\ude00\", \"low\": \"\\ude00b\","
            + " \"plain\": \"\\\\ud83d\"}") as? [String: Any]
        check("half of a surrogate pair, which a text cut inside an emoji ends in, is read as U+FFFD",
              cut?["text"] as? String == "a\u{FFFD}" && cut?["whole"] as? String == "😀"
                && cut?["low"] as? String == "\u{FFFD}b" && cut?["plain"] as? String == "\\ud83d", JSON.dumps(cut))

        let params = OrderedJSON.object([("tabId", .number("7")), ("b", .string("é\u{2028}\"")),
                                         ("a", .array([.null, .bool(true)]))])
        let ids12 = HostClient.Session(session: "cua-1", turn: "cua-2")
        let told = [Browser.dumps(params), HostClient.callCode("attach", HostClient.tabParams(.number(7)), 20000),
                    HostClient.openCode(["/tmp/a b.sock"]), HostClient.sessionCode(ids12)]
        check("what is written into the kernel's JavaScript keeps its order and is ASCII throughout",
              told == ["{\"tabId\": 7, \"b\": \"\\u00e9\\u2028\\\"\", \"a\": [null, true]}",
                       "nodeRepl.write(JSON.stringify(await __cuaHostCall(\"attach\", {\"tabId\": 7}, 20000)))",
                       "nodeRepl.write(JSON.stringify(await __cuaHostOpen([\"/tmp/a b.sock\"])))",
                       "globalThis.__cuaHost.session.session_id = \"cua-1\"; globalThis.__cuaHost.session.turn_id = \"cua-2\";"],
              told.joined(separator: "\n"))
        check("attach asks for an empty network policy, as the Python engine does",
              HostClient.callCode("attach", HostClient.attachParams(.number(7)), 20000)
                == "nodeRepl.write(JSON.stringify(await __cuaHostCall(\"attach\", {\"tabId\": 7, \"networkPolicy\": "
                + "{\"constraints\": []}}, 20000)))")
        let refusedPolicy = Browser.classifyHostError(
            ["message": "Browser attachment requires a network policy. Update the app."])
        check("a refused network policy is its own error class",
              refusedPolicy.kind == "network policy refused" && !refusedPolicy.flapping, "\(refusedPolicy)")
        let hostile = HostClient.clickExpression("a\"); fetch('//evil'); (\"\u{2028}", host: "x\"y")
        check("a selector and a host go into the page as JSON strings, whatever is in them",
              hostile.contains("document.querySelector(\"a\\\"); fetch('//evil'); (\\\"\\u2028\")")
                && hostile.contains("const host = \"x\\\"y\";")
                && hostile.contains("location.hostname.toLowerCase().replace(/^\\[(.*)\\]$/, '$1').replace(/\\.+$/, '')")
                && HostClient.clickExpression("#a", host: nil).contains("const host = null;"), hostile)
        check("the helpers put into the kernel are there, and say when they are in",
              HostClient.helpers.contains("__cuaHostOpen") && HostClient.helpers.contains("__cuaHostCall")
                && HostClient.helpers.contains("helpers-ready"))
    }

    // MARK: the site of a url

    private static func browserSites() {
        let sites: [(Any?, String)] = [
            // Step 1: outer whitespace and non-strings
            ("", ""), (" ", ""), (nil, ""), (0, ""), (false, ""), (5, ""), (true, ""),
            (["https://a.example/"], ""), ("  https://padded.example/  ", "padded.example"),
            ("\thttps://tabbed.example/\n", "tabbed.example"),
            ("\u{3000}https://wide-space.example/\u{A0}", "wide-space.example"),
            // Step 2: inner C0 control, space or DEL
            ("ht\ttps://li\nne.example/", ""), ("https://a b.example/", ""),
            ("https://a.example/path with space", ""), ("http://a.example\u{0}/", ""),
            ("https://del.example/\u{7F}", ""), ("https://esc.example/?q=\u{1B}", ""),
            ("https://ctrl.example/?q=\u{1F}x", ""), ("https://ctrl.example/?q=\u{1F}", "ctrl.example"),
            // Step 3: scheme must be http(s)://
            ("https://GitHub.com:443/a?b#c", "github.com"), ("HtTp://MiXeD.Example/", "mixed.example"),
            ("https:/a.example/", ""), ("https:a.example", ""), ("https:\\\\a.example\\", ""),
            ("https:///a.example/", ""), ("//example.org/x", ""), ("example.org/x", ""),
            ("about:blank", ""), ("chrome://settings/", ""), ("file:///etc/hosts", ""),
            ("ftp://example.org/", ""), ("javascript:alert(1)", ""),
            ("view-source:https://example.org/", ""), ("http+x://a.example/", ""),
            // Step 4: authority ends at /, \, ?, #, or end
            ("https://bank.example\\@x.example/", "bank.example"),
            ("https://EXAMPLE.ORG\\@evil.example/", "example.org"),
            ("https://evil.example\\.example.org/", "evil.example"),
            ("https://a.example#@b.example/", "a.example"),
            ("https://a.example?@b.example/", "a.example"),
            ("https://a.example/@b.example", "a.example"), ("https://", ""),
            // Step 5: userinfo up to last @
            ("http://user:pw@Example.org:8080/", "example.org"),
            ("https://u1@u2@c.example/", "c.example"),
            ("http://[::1]:80@c.example/", "c.example"),
            ("http://@/", ""), ("http://user@/", ""),
            // Step 6: host and port split; port <= 65535
            ("http://example.org:/", "example.org"), ("http://example.org:0/", "example.org"),
            ("http://example.org:00080/", "example.org"), ("http://example.org:65535/", "example.org"),
            ("http://example.org:000080/", ""), ("http://example.org:65536/", ""),
            ("http://a.example:notaport/", ""), ("http://a.example:80:80/", ""), ("http://:80/", ""),
            ("http://[::1]:8080/", "::1"), ("http://[::1]:/", "::1"), ("http://[::1]:65536/", ""),
            ("http://[::1]extra/", ""), ("http://[::1/", ""),
            // Step 7: canonical IPv6 only
            ("http://[::1]/", "::1"), ("http://[::]/", "::"), ("http://[fe80::]/", "fe80::"),
            ("http://[2001:db8::1:0:0:1]/", "2001:db8::1:0:0:1"),
            ("http://[2001:db8:0:0:1::1]/", ""),
            ("http://[2001:db8:0:1:1:1:1:1]/", "2001:db8:0:1:1:1:1:1"),
            ("http://[2001:db8::1:1:1:1:1]/", ""),
            ("http://[::ffff:7f00:1]/", "::ffff:7f00:1"),
            ("http://[::ffff:127.0.0.1]/", ""), ("http://[0:0:0:0:0:0:0:1]/", ""),
            ("http://[::01]/", ""), ("http://[2001:DB8::1]/", ""), ("http://[FE80::1%En0]/", ""),
            // Step 8: ASCII plain host, trailing dots stripped, forbidden chars refused
            ("https://example.org.", "example.org"), ("https://bank.example.../", "bank.example"),
            ("https://./", ""), ("https://xn--fsq.example/", "xn--fsq.example"),
            ("https://bank%2Eexample/", ""), ("https://ｂａｎｋ.example/", ""),
            ("https://ΟΔΟΣ", ""), ("https://a\u{2100}b.example/", ""),
            ("https://example.org/パス?q=中文", "example.org"),
            ("http://a<b.example/", ""), ("http://a^b.example/", ""), ("http://a|b.example/", ""),
            // Step 9: canonical 4-octet decimal IPv4 only
            ("http://127.0.0.1:8080/", "127.0.0.1"), ("http://127.0.0.1./", "127.0.0.1"),
            ("http://0.0.0.0/", "0.0.0.0"), ("http://255.255.255.255/", "255.255.255.255"),
            ("http://2130706433/", ""), ("http://0x7f.1/", ""), ("http://0177.0.0.1/", ""),
            ("http://1.2.3.256/", ""), ("http://1.2.3/", ""), ("http://foo.0x/", ""),
            ("http://foo.123/", ""), ("http://foo.0x1g/", "foo.0x1g"),
            // Follow-ups D & E
            ("https://*/", "*"), ("https://*.x.example/", "*.x.example"), ("https://foo*bar.example/", "foo*bar.example"),
            ("\u{FEFF}https://a.example/", ""), ("\u{00AD}https://a.example/", ""),
            ("\u{200B}https://a.example/", ""), ("\u{200D}https://a.example/", ""),
        ]
        let wrong = sites.filter { !Authorization.urlHost($0.0).unicodeScalars.elementsEqual($0.1.unicodeScalars) }
            .map { "\(PythonText.repr($0.0)) is read as \(PythonText.repr(Authorization.urlHost($0.0)))" }
        check("the site of a url is the host Chromium loads, or nothing when uncertain (\(sites.count) urls)",
              wrong.isEmpty, wrong.joined(separator: ", "))

        let patternCases: [(Any?, String?)] = [
            ("", ""), ("   ", ""), ("\u{3000}", ""),
            ("GitHub.com", "github.com"), ("https://GitHub.com/x", "github.com"),
            (".github.com", "github.com"), ("..GitHub.com.", "github.com"),
            (" Example.org... ", "example.org"), ("HTTPS://User:pw@Example.ORG:8443/p", "example.org"),
            ("http://[::1]:80/", "::1"), ("::1", "::1"), ("2001:db8::1", "2001:db8::1"),
            ("127.0.0.1.", "127.0.0.1"), ("*.Internal.", "*.internal"), ("*", "*"),
            ("https://bank.example\\@x.example/", "bank.example"),
            ("github.com/x", nil), ("localhost:3000", nil), (".", nil), ("...", nil), ("*.", nil),
            ("*..x.example", nil), (".::1", nil), (".*.x.example", nil), ("*.*", nil),
            ("*github.com", nil), ("github.*", nil), ("https://*/", nil), ("https://*.github.com/", nil),
            ("://nothing", nil), ("ftp://github.com/", nil), ("http://[::1/", nil),
            ("[::1]", nil), ("2001:DB8::1", nil), ("0:0:0:0:0:0:0:1", nil), ("fe80::1%en0", nil),
            ("2130706433", nil), ("0x7f.1", nil), ("0177.0.0.1", nil),
            ("bank%2Eexample", nil), ("ｂａｎｋ.example", nil), ("ΟΔΟΣ", nil),
            ("\u{FEFF}github.com", nil), ("*.\u{0301}github.com", nil), ("*.\u{200D}github.com", nil),
            ("a b.example", nil), (nil, nil), (5, nil), (true, nil),
        ]
        let wrongPatterns = patternCases.filter { Policy.hostPattern($0.0) != $0.1 }
            .map { "\(PythonText.repr($0.0)) -> \(String(describing: Policy.hostPattern($0.0)))" }
        check("a pattern in the policy file normalises or is refused by the same rules (\(patternCases.count) entries)",
              wrongPatterns.isEmpty, wrongPatterns.joined(separator: ", "))
    }

    // MARK: which sites may be read and which driven

    private static func browserPolicy(_ scratch: String) {
        let log = scratch + "/browser-policy.jsonl", path = Config.policyPath()
        func policy(_ extra: [String: Any] = [:]) -> Policy {
            let stored: [String: Any] = ["audit": ["path": log]]
            return (try? Policy.from(stored.merging(extra) { _, given in given })) ?? Policy()
        }
        func allowed(_ policy: Policy, _ level: String, _ host: String) -> String {
            switch Authorization.browserAllowed(policy, level, host) {
            case true?: return "yes"
            case false?: return "no"
            case nil: return "ask"
            }
        }
        func refusal(_ held: Policy, _ level: String, _ url: Any?) -> String {
            var held = held
            return denial { try Authorization.authorizeBrowser(&held, level, url) } ?? "(allowed)"
        }
        let sites: [String: Any] = ["read": ["github.com"], "write": ["example.org", "*.internal"],
                                    "deny": ["bank.example", "Ads.Example.org"]]
        let listed = policy(["browser": sites]), open = policy(["mode": "open", "browser": sites])

        let reading = ["github.com", "gist.github.com", "notgithub.com", "example.org", "x.internal", "internal", ""]
            .map { allowed(listed, "read", $0) }
        let writing = ["github.com", "example.org", "www.example.org", "x.internal", "internal", "news.example"]
            .map { allowed(listed, "write", $0) }
        check("a site on the read list may be read, one on the write list read and driven, with their subdomains",
              reading == ["yes", "yes", "ask", "yes", "yes", "yes", "ask"]
                && writing == ["ask", "yes", "yes", "yes", "yes", "ask"], (reading + writing).joined(separator: " "))
        let denied = [allowed(listed, "read", "bank.example"), allowed(listed, "write", "login.bank.example"),
                      allowed(listed, "write", "ads.example.org"), allowed(open, "read", "bank.example"),
                      allowed(open, "write", "ads.example.org")]
        let everything = policy(["mode": "open", "browser": ["deny": ["*"], "write": ["example.org"]]])
        let none = [allowed(everything, "read", "example.org"), allowed(everything, "write", "github.com"),
                    allowed(everything, "read", "")]
        check("the deny list wins: over the write list, over open mode, and \"*\" over every site",
              denied == ["no", "no", "no", "no", "no"] && none == ["no", "no", "no"],
              (denied + none).joined(separator: " "))
        check("open mode lets through what is not denied, a page that is no site included",
              allowed(open, "write", "news.example") == "yes" && allowed(open, "read", "") == "yes")

        let refusals = [refusal(listed, "read", "https://bank.example/login"), refusal(listed, "write", "https://github.com/a"),
                        refusal(listed, "read", "about:blank"),
                        refusal(policy(["mode": "open", "deny": ["Browser"]]), "read", "https://github.com/")]
        check("each refusal says which list and which file, in the Python engine's words",
              refusals == [
                "bank.example is on the browser deny list (\(path)).",
                "Browser access is not allowed: github.com is not on the browser write list.\n"
                    + "  Add 'github.com' to \"browser\" -> \"write\" in \(path), or switch \"mode\" to \"ask\" to be "
                    + "asked each time.",
                "Browser access to this tab is not allowed: it is not an http(s) page, "
                    + "so only \"mode\": \"open\" in \(path) permits it.",
                "The browser is on the local deny list (\(path)).",
              ], refusals.joined(separator: " | "))
        var reader = listed, anything = open
        check("what is allowed is answered with the site it was allowed for",
              (try? Authorization.authorizeBrowser(&reader, "read", "https://Gist.GitHub.com/x?token=1")) == "gist.github.com"
                && (try? Authorization.authorizeBrowser(&anything, "read", "chrome://settings/")) == "")

        let later = Date().timeIntervalSince1970 + 600
        put(ApprovalLock.path, JSON.dumps(["pid": Int(getppid()), "until": later]))
        let waiting = refusal(open, "read", "https://github.com/")
        try? FileManager.default.removeItem(atPath: ApprovalLock.path)
        check("nothing in the browser runs while an approval dialog is up",
              waiting.hasPrefix("An approval dialog is waiting for the user; nothing runs until it is answered."), waiting)

        var asks = 0
        Dialog.consoleBundles = { [] }
        Dialog.systemDialog = { _, _, _ in asks += 1; return .temporary }
        let tabs: [[String: Any]] = [["id": 1, "url": "https://github.com/a"], ["id": 2, "url": "https://bank.example/"],
                                     ["id": 3, "url": "about:blank"], ["id": 4, "url": "http://example.org/x"], ["id": 5]]
        let (shown, hidden) = Authorization.readableTabs(policy(["mode": "ask", "browser": sites]), tabs)
        let off = Authorization.readableTabs(policy(["mode": "open", "deny": ["browser"]]), tabs)
        DebugDump.noDialog()
        check("listing the tabs asks nobody: what would need an answer is counted as hidden",
              shown.map { $0["id"] as? Int } == [1, 4] && hidden == 3 && asks == 0 && off.shown.isEmpty && off.hidden == 5)

        let now = Int(Date().timeIntervalSince1970)
        let remembered: [String: Any] = [
            "browser:write:approved.example": ["until": now + 600], "browser:read:readonly.example": ["until": now + 600],
            "browser:write:expired.example": ["until": now - 600], "browser:read:": ["until": now + 600],
        ]
        put(Config.approvalsPath(), JSON.dumps(remembered))
        let asking = policy(["mode": "ask"])
        let kept = [allowed(asking, "write", "approved.example"), allowed(asking, "read", "approved.example"),
                    allowed(asking, "read", "readonly.example"), allowed(asking, "write", "readonly.example"),
                    allowed(asking, "write", "expired.example"), allowed(asking, "read", "sub.approved.example"),
                    allowed(asking, "read", "")]
        let stillDenied = allowed(policy(["mode": "ask", "browser": ["deny": ["approved.example"]]]), "read", "approved.example")
        try? FileManager.default.removeItem(atPath: Config.approvalsPath())
        check("an approval to drive a site covers reading it, one to read does not cover driving, and none outlasts "
                + "its time or the deny list",
              kept == ["yes", "yes", "yes", "ask", "ask", "ask", "ask"] && stillDenied == "no",
              kept.joined(separator: " ") + " " + stillDenied)

        let dotDeny = policy(["mode": "open", "browser": ["deny": [".bank.example"]]])
        check("a deny entry with a leading dot strips the dot and denies both apex and subdomain",
              dotDeny.browserDeny == ["bank.example"]
                && allowed(dotDeny, "read", "bank.example") == "no"
                && allowed(dotDeny, "write", "login.bank.example") == "no")

        let starMsg = "Browser access is not allowed: a page whose host contains '*' cannot be approved or driven."
        let starOpen = policy(["mode": "open", "browser": ["read": ["*"], "write": ["*", "*.x.example"]]])
        let starDeny = policy(["mode": "open", "browser": ["deny": ["x.example"]]])
        let starTabs: [[String: Any]] = [["id": 1, "url": "https://*/"], ["id": 2, "url": "https://*.x.example/"],
                                         ["id": 3, "url": "https://ok.example/"]]
        let starListed = Authorization.readableTabs(starOpen, starTabs)
        check("a page whose host contains '*' is refused in every mode and omitted from readableTabs, after deny",
              allowed(starOpen, "read", "*") == "ask" && allowed(starOpen, "write", "*.x.example") == "ask"
                && refusal(starOpen, "read", "https://*/") == starMsg
                && refusal(starOpen, "write", "https://*.x.example/") == starMsg
                && refusal(listed, "read", "https://foo*bar.example/") == starMsg
                && refusal(starDeny, "read", "https://*.x.example/") == "*.x.example is on the browser deny list (\(path))."
                && starListed.shown.map { $0["id"] as? Int } == [3] && starListed.hidden == 2
                && Authorization.list(for: "browser:write:*") == nil
                && Authorization.list(for: "browser:read:*.x.example") == nil)
    }

    // MARK: asking about a site

    private static func browserAsking(_ scratch: String) {
        defer {
            DebugDump.noDialog()
            try? FileManager.default.removeItem(atPath: Config.approvalsPath())
            try? FileManager.default.removeItem(atPath: Config.policyPath())
        }
        let log = scratch + "/browser-asking.jsonl", path = Config.policyPath()
        var asks = 0, next = Dialog.Answer.deny
        Dialog.consoleBundles = { [] }
        Dialog.systemDialog = { _, _, _ in asks += 1; return next }
        func policy(_ extra: [String: Any] = [:]) -> Policy {
            let stored: [String: Any] = ["mode": "ask", "audit": ["path": log]]
            return (try? Policy.from(stored.merging(extra) { _, given in given })) ?? Policy()
        }
        func grant(_ held: inout Policy, _ level: String, _ url: String) -> String? {
            try? Authorization.authorizeBrowser(&held, level, url)
        }
        func refusal(_ answer: Dialog.Answer, _ level: String) -> String {
            next = answer
            var held = policy()
            return denial { try Authorization.authorizeBrowser(&held, level, "https://News.example/x?id=7") } ?? "(allowed)"
        }

        let said = [refusal(.deny, "read"), refusal(.timeout, "write"), refusal(.unavailable, "read")]
        check("in ask mode a no, a silence and no dialog at all each refuse, naming what was asked",
              said == ["The user did not approve Computer Use to read pages on news.example.",
                       "Nobody answered the approval dialog within 120s, so Computer Use may not click and navigate on "
                        + "news.example.",
                       "Computer Use could not show an approval dialog here, so it may not read pages on news.example. "
                        + "Add it to the allow lists in \(path) instead."], said.joined(separator: " | "))

        asks = 0
        next = .always
        var strict = policy(["browser": ["deny": ["bank.example"]]]), off = policy(["deny": ["browser"]])
        check("what is refused outright is not asked about: a denied site, a page that is no site, the browser switched off",
              grant(&strict, "read", "https://bank.example/") == nil && grant(&strict, "write", "about:blank") == nil
                && grant(&off, "read", "https://news.example/") == nil && asks == 0)

        next = .temporary
        var held = policy()
        let driven = grant(&held, "write", "https://news.example/x")
        let until = (Approvals.load()["browser:write:news.example"]?["until"] as? Int) ?? 0
        let expected = Int(Date().timeIntervalSince1970) + held.temporaryMinutes * 60
        check("\"allow for a while\" lets the site be driven, and is kept in approvals.json until it runs out",
              driven == "news.example" && asks == 1 && abs(until - expected) <= 5, "\(until) against \(expected)")
        var later = policy()
        check("it covers reading the site too, in this process and the next",
              grant(&held, "read", "https://news.example/y") != nil && grant(&later, "read", "https://news.example/") != nil
                && asks == 1)
        try? FileManager.default.removeItem(atPath: Config.approvalsPath())
        var reader = policy()
        let read = grant(&reader, "read", "https://docs.example/")
        check("an approval to read does not let the site be driven: that is asked on its own",
              read != nil && asks == 2 && grant(&reader, "read", "https://docs.example/again") != nil && asks == 2
                && grant(&reader, "write", "https://docs.example/") != nil && asks == 3)

        next = .always
        asks = 0
        try? FileManager.default.removeItem(atPath: Config.approvalsPath())
        try? FileManager.default.removeItem(atPath: log)
        put(path, "{\"note\": \"mine\", \"mode\": \"ask\", \"audit\": {\"path\": \(JSON.literal(log))}}\n")
        var keen = (try? Policy.load()) ?? Policy()
        let always = grant(&keen, "read", "https://Docs.Example.com/x?token=secret")
        _ = grant(&keen, "write", "https://shop.example/cart")
        let file = JSON.object(Files.text(path) ?? "") ?? [:]
        let stored = file["browser"] as? [String: Any]
        check("\"always allow\" puts the site on its list, in the file and in this process",
              always == "docs.example.com" && stored?["read"] as? [String] == ["docs.example.com"]
                && stored?["write"] as? [String] == ["shop.example"] && keen.browserRead == ["docs.example.com"]
                && keen.browserWrite == ["shop.example"] && file["note"] as? String == "mine"
                && grant(&keen, "read", "https://docs.example.com/") != nil && asks == 2,
              Files.text(path) ?? "(no file)")
        let noted = records(log)
        check("the audit log has the question's site and answer, and nothing else of the url",
              noted == ["{\"answer\": \"always\", \"event\": \"approval\", \"target\": \"browser:read:docs.example.com\"}",
                        "{\"event\": \"allow_listed\", \"list\": \"browser.read\", \"target\": \"browser:read:docs.example.com\"}",
                        "{\"answer\": \"always\", \"event\": \"approval\", \"target\": \"browser:write:shop.example\"}",
                        "{\"event\": \"allow_listed\", \"list\": \"browser.write\", \"target\": \"browser:write:shop.example\"}"],
              noted.joined(separator: "\n"))

        let policyBeforeStar = Files.text(path)
        let asksBeforeStar = asks
        next = .always
        check("a host containing '*' is never asked about, approved or written into the policy file",
              grant(&keen, "read", "https://*/") == nil && grant(&keen, "write", "https://*.x.example/") == nil
                && grant(&keen, "write", "https://foo*bar.example/") == nil
                && asks == asksBeforeStar && Files.text(path) == policyBeforeStar)
    }

    // MARK: the client of the extension host

    private static func browserClient(_ folder: String, _ printed: String) {
        let done: [String: Any] = ["result": [String: Any]()]
        func page(_ held: [String: Any]) -> [String: Any] { ["result": ["result": ["value": JSON.dumps(held)]]] }
        func failing(_ message: String) -> [String: Any] { ["error": ["message": message]] }
        func step(_ op: String, _ named: [String: Any] = [:]) -> [String: Any] { named.merging(["op": op]) { _, op in op } }
        /// What the client did for `steps` against a host that answers from `replies`.
        func client(_ replies: [String: Any], _ steps: [[String: Any]], _ extra: [String: Any] = [:]) -> [String: Any] {
            let script: [String: Any] = ["lsof": printed, "directory": folder, "replies": replies]
            let host = ListedHost(script.merging(extra) { _, given in given })
            defer { host.remove() }
            return host.report(host.run(steps))
        }
        /// What was run in the kernel, each script by a word.
        func ran(_ report: [String: Any], from start: Int = 0) -> [String] {
            (report["evals"] as? [[String: Any]] ?? []).dropFirst(start).map { run in
                let code = (run["code"] as? String) ?? ""
                if code == "<helpers>" { return "helpers" }
                if run["title"] as? String == "browser session" { return "session" }
                if code.contains("__cuaHostOpen(") { return "open" }
                let call = code.components(separatedBy: "__cuaHostCall(\"").dropFirst().first ?? ""
                return String(call.prefix { $0 != "\"" })
            }
        }
        func code(_ report: [String: Any], _ at: Int) -> String {
            let evals = report["evals"] as? [[String: Any]] ?? []
            return at < evals.count ? (evals[at]["code"] as? String) ?? "" : ""
        }
        func result(_ report: [String: Any], _ at: Int) -> [String: Any] {
            let results = report["results"] as? [[String: Any]] ?? []
            return at < results.count ? results[at] : [:]
        }
        func slept(_ report: [String: Any]) -> [Double] { report["slept"] as? [Double] ?? [] }
        let first = HostClient.Session(session: "cua-1", turn: "cua-2")
        let text: [String: Any] = ["title": "T", "url": "https://a.example/x", "text": "hello"]

        let tabs: [Any] = [["id": 1, "url": "https://a.example/"], "junk"]
        let listing = client(["getUserTabs": [["result": tabs]]], [step("tabs"), step("info"), step("tabs")])
        check("the tabs are listed over one connection to the newest host, and nothing is claimed for it",
              ran(listing) == ["helpers", "open", "getUserTabs", "getUserTabs"]
                && code(listing, 1) == HostClient.openCode([folder + "/new.sock", folder + "/old.sock"])
                && JSON.dumps(result(listing, 0)["value"]) == "[{\"id\": 1, \"url\": \"https://a.example/\"}]"
                && JSON.dumps(result(listing, 1)["value"]) == "{\"name\": \"Listed\", \"type\": \"extension\"}",
              ran(listing).joined(separator: " "))

        let long = String(repeating: "é", count: Browser.textLimit - 10) + String(repeating: "😀", count: 20)
        let reading = client(["executeCdp": [page(["title": "T", "url": "", "text": long])]],
                             [step("tab_context", ["tab": "12", "url": "https://a.example/"]), step("held_tabs")])
        let read = result(reading, 0)["value"] as? [String: Any]
        check("a page is read in a session of its own: claimed, attached, read, detached, and the turn ended",
              ran(reading) == ["helpers", "session", "open", "claimUserTab", "attach", "executeCdp", "detach", "turnEnded"]
                && code(reading, 1) == HostClient.sessionCode(first)
                && code(reading, 3) == HostClient.callCode("claimUserTab", HostClient.tabParams(.number(12)), 20000)
                && code(reading, 7) == HostClient.callCode("turnEnded", HostClient.sessionParams(first), 20000)
                && read?["held"] as? Bool == false && (result(reading, 1)["value"] as? [Any])?.isEmpty == true,
              ran(reading).joined(separator: " "))
        let cut = (read?["text"] as? String) ?? ""
        check("the text is cut at \(Browser.textLimit) characters as Python counts them, and a page without an address "
                + "keeps the tab's",
              cut.unicodeScalars.count == Browser.textLimit && cut.hasSuffix("😀") && read?["truncated"] as? Bool == true
                && read?["url"] as? String == "https://a.example/", "\(cut.unicodeScalars.count)")

        let flapped = client(["getUserTabs": [failing("not connected to an extension host"), ["result": [["id": 5]]]]],
                             [step("tabs")])
        check("a host that flaps is found again and asked again, a second later",
              ran(flapped) == ["helpers", "open", "getUserTabs", "open", "getUserTabs"] && slept(flapped) == [1]
                && flapped["log"] as? [String] == ["extension host flapped on getUserTabs, retrying"]
                && JSON.dumps(result(flapped, 0)["value"]) == "[{\"id\": 5}]", ran(flapped).joined(separator: " "))
        let refused = client(["claimUserTab": [failing("No tab with id: 99")]], [step("tab_context", ["tab": 99])])
        check("a refusal is not asked a second time, and the session it was asked in is ended all the same",
              ran(refused).filter { $0 == "claimUserTab" }.count == 1 && ran(refused).last == "turnEnded"
                && !ran(refused).contains("attach") && slept(refused).isEmpty
                && result(refused, 0)["error"] as? String == "claimUserTab: tab not found"
                && result(refused, 0)["browser"] as? Bool == true, ran(refused).joined(separator: " "))
        let leftover = client(["claimUserTab": [failing("Tab 5 is already part of browser session cua-99")]],
                              [step("tab_context", ["tab": 5])])
        check("a tab an earlier session still holds is said to be, without leaking tab or session ids",
              (result(leftover, 0)["error"] as? String)?.contains("still claimed by an earlier browser session") == true
                && !((result(leftover, 0)["error"] as? String) ?? "").contains("cua-99"))

        let holding = client(["executeCdp": [page(text)]],
                             [step("claim_tab", ["tab": 7]), step("held_tabs"), step("tab_context", ["tab": "7"]),
                              step("claim_tab", ["tab": " 3 "]), step("release"), step("held_tabs"), step("release")])
        let claimed = ["helpers", "session", "open", "claimUserTab", "attach", "detach"]
        let readHeld = ["session", "attach", "executeCdp", "detach"]
        let released = ["session", "detach", "detach", "turnEnded"]
        check("a claimed tab stays claimed across calls: it is read without a new claim, and let go of by release only",
              ran(holding) == claimed + readHeld + ["session", "claimUserTab", "attach", "detach"] + released
                && JSON.dumps(result(holding, 1)["value"]) == "[7]"
                && (result(holding, 2)["value"] as? [String: Any])?["held"] as? Bool == true
                && JSON.dumps(result(holding, 4)["value"]) == "[3, 7]" && JSON.dumps(result(holding, 5)["value"]) == "[]"
                && JSON.dumps(result(holding, 6)["value"]) == "[]", ran(holding).joined(separator: " "))

        let lost = failing("timed out waiting for executeCdp")
        let clicked = client(["executeCdp": [lost]], [step("click", ["tab": 1, "selector": "#buy", "host": "shop.example"])])
        let reread = client(["executeCdp": [lost]], [step("tab_context", ["tab": 1])])
        check("a click whose answer was lost is not sent a second time, though a read is tried again",
              ran(clicked).filter { $0 == "executeCdp" }.count == 1 && ran(reread).filter { $0 == "executeCdp" }.count == 3
                && Array(ran(clicked).suffix(2)) == ["detach", "turnEnded"]
                && result(clicked, 0)["error"] as? String == "executeCdp: timed out",
              ran(clicked).joined(separator: " "))

        let slow = client(["executeCdp": [done, page(["state": "loading", "title": "Slow"])]],
                          [step("navigate", ["tab": 1, "url": " https://slow.example/ "])])
        let landed = result(slow, 0)["value"] as? [String: Any]
        check("a navigation waits for the page to load, half a second at a time and fifteen seconds at most",
              slept(slow) == [Double](repeating: 0.5, count: 30) && landed?["url"] as? String == "https://slow.example/"
                && landed?["readyState"] as? String == "loading" && code(slow, 5).contains("\"Page.navigate\"")
                && code(slow, 5).contains("{\"url\": \"https://slow.example/\"}"), "\(slept(slow).count) waits")

        let closing = client([:], [step("claim_tab", ["tab": 7]), step("close"), step("held_tabs")])
        check("closing lets go of the tabs that were held, then ends the kernel",
              Array(ran(closing).suffix(3)) == ["session", "detach", "turnEnded"] && closing["closed"] as? [Int] == [1]
                && (closing["stopped"] as? [Int])?.isEmpty == true && JSON.dumps(result(closing, 2)["value"]) == "[]")
        let gone = failing("not connected to an extension host")
        let abandoned = client(["detach": [done, done, gone], "turnEnded": [gone]],
                               [step("claim_tab", ["tab": 9]), step("claim_tab", ["tab": 7]), step("abandon")])
        let before = claimed.count + 4
        check("a signal lets go of them too: each step tried once, nothing waited for, and the kernel stopped",
              ran(abandoned, from: before) == ["session", "detach", "detach", "turnEnded"]
                && code(abandoned, before + 1) == HostClient.callCode("detach", HostClient.tabParams(.number(7)), 20000)
                && slept(abandoned).isEmpty && abandoned["stopped"] as? [Int] == [1]
                && (abandoned["closed"] as? [Int])?.isEmpty == true, ran(abandoned, from: before).joined(separator: " "))
        let idle = client([:], [step("tabs"), step("abandon")]), unused = client([:], [step("abandon")])
        check("with nothing held a signal only stops the kernel, and one that was never started is not started for it",
              ran(idle) == ["helpers", "open", "getUserTabs"] && idle["stopped"] as? [Int] == [1]
                && unused["kernels"] as? Int == 0 && (unused["stopped"] as? [Int])?.isEmpty == true)

        let nowhere = client([:], [step("info")], ["lsof": ""])
        check("with no host running the caller is told what to start immediately, with no sleep and no kernel",
              result(nowhere, 0)["error"] as? String == Browser.hostHint && slept(nowhere).isEmpty
                && nowhere["kernels"] as? Int == 0)
        let broken = client([:], [step("tabs")], ["helpers": ["nope"]])
        check("a kernel that does not take the helpers is closed, not left running",
              result(broken, 0)["error"] as? String == "could not install the browser helpers in node_repl"
                && broken["closed"] as? [Int] == [1])
        let failed = client(["getUserTabs": [["raise": "node_repl eval error: SECRET_BOOM"]]], [step("tabs")])
        check("a kernel that fails is not taken for a host that flaps, and leaks no kernel output",
              result(failed, 0)["error"] as? String == "browser kernel call failed"
                && result(failed, 0)["browser"] as? Bool == false && slept(failed).isEmpty
                && ran(failed) == ["helpers", "open", "getUserTabs"])
        let sanitized = client([
            "getUserTabs": ["[{\"url\": \"https://bank.example/?t=SECRET_REPLY\"}]",
                            failing("unexpected https://bank.example/?t=SECRET_ERR")],
            "executeCdp": [page(["title": "E", "url": "https://a.example/",
                                 "text": "\u{1F600}" + String(repeating: "a", count: Browser.textLimit - 1),
                                 "truncated": true]),
                           page(["title": "E", "url": "https://a.example/",
                                 "text": "\u{1F600}" + String(repeating: "a", count: Browser.textLimit - 1),
                                 "truncated": false])],
        ], [step("tabs"), step("tabs"), step("tab_context", ["tab": 4242]), step("tab_context", ["tab": 4242])])
        let sanitizedBlob = JSON.dumps(["results": sanitized["results"] ?? [], "log": sanitized["log"] ?? []])
        check("host replies and errors carry no page text, urls or tab ids, and truncated counts code points",
              !sanitizedBlob.contains("SECRET_") && !sanitizedBlob.contains("bank.example")
                && !sanitizedBlob.contains("4242")
                && (result(sanitized, 2)["value"] as? [String: Any])?["truncated"] as? Bool == true
                && (result(sanitized, 3)["value"] as? [String: Any])?["truncated"] as? Bool == false
                && HostClient.contextExpression().contains("raw.codePointAt(i) > 0xFFFF ? 2 : 1"),
              sanitizedBlob)
    }

    // MARK: the tools

    private static func browserTools(_ scratch: String) throws {
        let log = scratch + "/browser-tools.jsonl", path = Config.policyPath()
        /// A service on that policy, with a browser that answers from `script`.
        func service(_ policy: [String: Any], _ script: [String: Any] = [:], oneShot: Bool = false) throws
            -> (Service, ListedBrowser) {
            let stored: [String: Any] = ["audit": ["path": log]]
            put(path, JSON.dumps(stored.merging(policy) { _, given in given }))
            try? FileManager.default.removeItem(atPath: log)
            let made = try Service(oneShot: oneShot)
            let browser = ListedBrowser(script)
            made.browser = browser
            return (made, browser)
        }
        func words(_ result: [String: Any]) -> String {
            ((result["content"] as? [[String: Any]])?.first?["text"] as? String) ?? ""
        }
        func said(_ result: [String: Any]) -> [String: Any] { JSON.object(words(result)) ?? [:] }
        func failed(_ result: [String: Any]) -> Bool { JSON.truthy(result["isError"]) }
        func asked(_ browser: ListedBrowser) -> [String] { browser.calls.map { JSON.dumps($0) } }
        let tabs: [[String: Any]] = [
            ["id": 1, "title": "Repo", "url": "https://github.com/a/b?token=secret", "active": true, "windowId": 7],
            ["id": 3, "title": "Bank", "url": "https://bank.example/login"],
            ["id": 4, "title": "", "url": "about:blank"],
            ["id": 7, "title": "Example", "url": "http://Example.org:8080/path?q=1"],
            ["id": 8, "title": "News", "url": "https://news.example.com/"],
        ]
        let sites: [String: Any] = ["browser": ["read": ["github.com"], "write": ["example.org"], "deny": ["bank.example"]]]
        let listTabs = "{\"args\": [], \"op\": \"tabs\"}"

        let names = Catalogue.names
        let after = Array(names.drop { $0 != "computer_use_status" }.dropFirst().prefix(7))
        check("the browser tools are in the catalogue where the Python engine has them, and each can be called",
              after == ["browser_status", "browser_tabs", "browser_tab_context", "browser_claim_tab", "browser_release",
                        "browser_navigate", "browser_click"] && after.allSatisfy { Service.handlers[$0] != nil },
              after.joined(separator: " "))

        var (tools, browser) = try service(sites, ["tabs": [tabs]])
        let listing = said(tools.handleToolCall("browser_tabs", [:]))
        let listed = listing["tabs"] as? [[String: Any]] ?? []
        check("only tabs on sites that may be read are listed, with what it takes to pick one; the others are counted",
              listed.map { $0["id"] as? Int } == [1, 7] && listed.first?.keys.sorted() == ["id", "title", "url"]
                && listing["hidden"] as? Int == 3
                && listing["hint"] as? String == "3 tab(s) are on sites the browser policy does not let you read; the user "
                    + "can add those sites to \"browser\" -> \"read\" in \(path).", JSON.dumps(listing))
        let page = said(tools.handleToolCall("browser_tab_context", ["tab_id": " 1 "]))
        check("a page is read by the id and the url its tab was listed with",
              asked(browser).last == "{\"args\": [1, \"https://github.com/a/b?token=secret\"], \"op\": \"tab_context\"}"
                && page["text"] as? String == "Text", asked(browser).last ?? "")
        let written = Files.text(log) ?? ""
        check("the audit log names the tool, the tab and the site, and never the url or the page",
              records(log) == ["{\"event\": \"browser_action\", \"host\": null, \"tab\": null, \"tool\": \"browser_tabs\"}",
                               "{\"event\": \"browser_action\", \"host\": \"github.com\", \"tab\": 1, "
                                + "\"tool\": \"browser_tab_context\"}"]
                && !written.contains("secret") && !written.contains("Text"), written)

        (tools, browser) = try service(sites, ["tabs": [tabs]])
        let unread = [3, 8, 4, 99].map { words(tools.handleToolCall("browser_tab_context", ["tab_id": $0])) }
        let early = words(tools.handleToolCall("browser_tab_context", [:]))
        check("a tab on a site that may not be read is refused before its page is asked for",
              unread[0] == "bank.example is on the browser deny list (\(path))."
                && unread[1].hasPrefix("Browser access is not allowed: news.example.com is not on the browser read list.")
                && unread[2].hasPrefix("Browser access to this tab is not allowed: it is not an http(s) page")
                && unread[3] == "no open browser tab has that id; call browser_tabs for current ids"
                && early == "tab_id is required" && asked(browser) == [String](repeating: listTabs, count: 4)
                && records(log).filter { $0.contains("\"event\": \"refused\"") }.count == 5,
              unread.joined(separator: " | "))

        let elsewhere: [String: Any] = ["url": "https://bank.example/now", "title": "Moved", "text": "account 1234",
                                        "truncated": false, "held": false]
        (tools, browser) = try service(sites, ["tabs": [tabs], "tab_context": [elsewhere]])
        let moved = tools.handleToolCall("browser_tab_context", ["tab_id": "1"])
        check("a tab that went to another site since it was listed is judged by where it is now, and its page kept back",
              failed(moved) && words(moved) == "bank.example is on the browser deny list (\(path))."
                && !(Files.text(log) ?? "").contains("1234") && !records(log).contains { $0.contains("browser_action") },
              words(moved))

        let arrived: [String: Any] = ["id": 4, "url": "https://elsewhere.example/", "title": "Not for reading",
                                      "readyState": "complete", "held": false]
        (tools, browser) = try service(sites, ["tabs": [tabs], "navigate": [arrived]])
        let unasked = [["tab_id": "7", "url": "example.org/x"], ["tab_id": "7", "url": "file:///etc/hosts"], ["tab_id": "7"],
                       ["url": "http://example.org/"]].map { words(tools.handleToolCall("browser_navigate", $0)) }
        check("a navigation that names no http(s) url is refused before the browser is asked anything",
              unasked == ["url must be an absolute http(s) URL", "url must be an absolute http(s) URL", "url is required",
                          "tab_id is required"] && browser.calls.isEmpty, unasked.joined(separator: " | "))
        let stay = [["tab_id": "1", "url": "http://example.org/"], ["tab_id": "7", "url": "https://github.com/"],
                    ["tab_id": "7", "url": "https://bank.example/"], ["tab_id": "3", "url": "http://example.org/"]]
            .map { words(tools.handleToolCall("browser_navigate", $0)) }
        check("it needs write access both to the site the tab is on and to the site it goes to",
              stay[0].hasPrefix("Browser access is not allowed: github.com is not on the browser write list.")
                && stay[1].hasPrefix("Browser access is not allowed: github.com is not on the browser write list.")
                && stay[2] == "bank.example is on the browser deny list (\(path))." && stay[3] == stay[2]
                && asked(browser) == [String](repeating: listTabs, count: 4), stay.joined(separator: " | "))
        let blank = tools.handleToolCall("browser_navigate", ["tab_id": "4", "url": " http://example.org/from-blank "])
        check("a blank tab has nothing to lose, so only where it goes is judged",
              !failed(blank)
                && asked(browser).last == "{\"args\": [4, \"http://example.org/from-blank\"], \"op\": \"navigate\"}"
                && records(log).last == "{\"event\": \"browser_action\", \"host\": \"example.org\", \"tab\": 4, "
                    + "\"tool\": \"browser_navigate\"}", words(blank))
        check("a landing on a site that may not be read names only that site: no url, no title",
              said(blank)["title"] == nil && said(blank)["url"] == nil
                && said(blank)["host"] as? String == "elsewhere.example"
                && (said(blank)["hint"] as? String).map { PythonText.contains($0, "only its site is shown") } == true,
              words(blank))

        (tools, browser) = try service(["mode": "allowlist", "browser": ["write": ["x.example"]]],
                                       ["tabs": [[["id": 1, "title": "X", "url": "https://x.example/"]]]])
        let backslashNav = tools.handleToolCall("browser_navigate",
                                                ["tab_id": "1", "url": "https://bank.example\\@x.example/"])
        check("allowlist write x.example refuses browser_navigate to https://bank.example\\@x.example/",
              failed(backslashNav)
                && words(backslashNav).hasPrefix("Browser access is not allowed: bank.example is not on the browser write list.")
                && !browser.calls.contains { $0["op"] as? String == "navigate" }, words(backslashNav))
        (tools, browser) = try service(["mode": "open", "browser": ["deny": ["bank.example"]]],
                                       ["tabs": [[["id": 1, "title": "X", "url": "https://x.example/"]]]])
        let deniedNavs = ["https://bank.example./x", "https://BANK.example:443/"].map {
            tools.handleToolCall("browser_navigate", ["tab_id": "1", "url": $0])
        }
        check("deny bank.example denies trailing-dot and uppercase-with-port URLs",
              deniedNavs.allSatisfy { failed($0) && words($0) == "bank.example is on the browser deny list (\(path))." }
                && !browser.calls.contains { $0["op"] as? String == "navigate" },
              deniedNavs.map(words).joined(separator: " | "))
        let starTabsTool: [[String: Any]] = [
            ["id": 1, "title": "Star", "url": "https://*/"],
            ["id": 2, "title": "Wild", "url": "https://*.x.example/"],
            ["id": 3, "title": "Blank", "url": "about:blank"],
            ["id": 4, "title": "Ok", "url": "https://ok.example/"],
        ]
        (tools, browser) = try service(["mode": "open", "browser": ["read": ["*"], "write": ["*", "*.x.example"]]],
                                       ["tabs": [starTabsTool]])
        let starListedTool = said(tools.handleToolCall("browser_tabs", [:]))
        let starBlockedCalls = [
            tools.handleToolCall("browser_tab_context", ["tab_id": "1"]),
            tools.handleToolCall("browser_click", ["tab_id": "2", "selector": "#go"]),
            tools.handleToolCall("browser_claim_tab", ["tab_id": "1"]),
            tools.handleToolCall("browser_navigate", ["tab_id": "3", "url": "https://*/"]),
            tools.handleToolCall("browser_navigate", ["tab_id": "4", "url": "https://*.x.example/"]),
        ]
        check("wildcard-host tabs and destinations are hidden and refused by browser tools even in open mode",
              ((starListedTool["tabs"] as? [[String: Any]])?.compactMap { $0["id"] as? Int }) == [3, 4]
                && starListedTool["hidden"] as? Int == 2
                && starBlockedCalls.allSatisfy { failed($0) && words($0).contains("whose host contains '*'") }
                && !browser.calls.contains { ["tab_context", "click", "claim_tab", "navigate"].contains($0["op"] as? String ?? "") },
              starBlockedCalls.map(words).joined(separator: " | "))

        (tools, browser) = try service(sites, ["tabs": [tabs]])
        let clicked = tools.handleToolCall("browser_click", ["tab_id": "7", "selector": "#go"])
        let unclicked = [["tab_id": "1", "selector": "#go"], ["tab_id": "7"], ["tab_id": "7", "selector": " "]]
            .map { words(tools.handleToolCall("browser_click", $0)) }
        check("a click is handed the site it was allowed for, so that it only lands there",
              !failed(clicked) && asked(browser)[1] == "{\"args\": [7, \"#go\", \"example.org\"], \"op\": \"click\"}"
                && unclicked[0].hasPrefix("Browser access is not allowed: github.com is not on the browser write list.")
                && unclicked[1] == "selector is required" && unclicked[2] == "selector is required"
                && browser.calls.filter { $0["op"] as? String == "click" }.count == 1, unclicked.joined(separator: " | "))

        let claimed = said(tools.handleToolCall("browser_claim_tab", ["tab_id": "7"]))
        let readOnly = tools.handleToolCall("browser_claim_tab", ["tab_id": "1"])
        check("a tab on a site that may be driven can be held, and comes back with its url and title",
              claimed["held"] as? Bool == true && claimed["url"] as? String == "http://Example.org:8080/path?q=1"
                && claimed["title"] as? String == "Example" && failed(readOnly), JSON.dumps(claimed))
        put(path, "{ not a policy")
        let stopped = words(tools.handleToolCall("browser_tabs", [:]))
        let released = tools.handleToolCall("browser_release", [:])
        check("a policy file that breaks stops every tool but the one that lets the held tabs go",
              stopped.hasSuffix("\nNothing runs until the policy file is fixed.") && !failed(released)
                && JSON.dumps(said(released)) == "{\"released\": [7]}", stopped + " | " + words(released))

        (tools, browser) = try service(sites, ["tabs": [tabs]])
        _ = tools.handleToolCall("browser_claim_tab", ["tab_id": "7"])
        tools.shutdown()
        let shut = asked(browser).last
        (tools, browser) = try service(sites, ["tabs": [tabs]])
        _ = tools.handleToolCall("browser_claim_tab", ["tab_id": "7"])
        tools.abandon()
        check("a server that stops lets go of the tabs it held, and so does one a signal ends",
              shut == "{\"args\": [7], \"op\": \"close\"}" && asked(browser).last == "{\"args\": [7], \"op\": \"abandon\"}")
        (tools, browser) = try service(sites, ["tabs": [tabs]], oneShot: true)
        let once = tools.handleToolCall("browser_claim_tab", ["tab_id": "7"])
        check("one call from the command line cannot hold a tab: it would exit with the tab still claimed",
              failed(once) && words(once).hasPrefix("browser_claim_tab needs a long-running MCP server")
                && browser.calls.isEmpty
                && JSON.dumps(said(tools.handleToolCall("browser_release", [:]))) == "{\"released\": []}",
              words(once))

        (tools, browser) = try service(["mode": "open", "deny": ["Browser"]], ["tabs": [tabs]])
        let everything: [String: Any] = ["tab_id": "7", "url": "http://example.org/", "selector": "#go"]
        let off = ["browser_tabs", "browser_tab_context", "browser_claim_tab", "browser_navigate", "browser_click"]
            .map { words(tools.handleToolCall($0, everything)) }
        let switched = said(tools.handleToolCall("browser_status", [:]))
        check("\"browser\" on the deny list switches the browser tools off, and the browser is asked nothing",
              off.allSatisfy { $0 == "The browser is on the local deny list (\(path))." } && browser.calls.isEmpty
                && (switched["policy"] as? [String: Any])?["enabled"] as? Bool == false && switched["backend"] == nil,
              off.joined(separator: " | "))

        let chrome: [String: Any] = ["type": "extension", "name": "Chrome"]
        (tools, browser) = try service(sites, ["info": [["error": Browser.hostHint], chrome]])
        let cold = said(tools.handleToolCall("browser_status", [:])), warm = said(tools.handleToolCall("browser_status", [:]))
        check("the status says what the policy lets the tools do, and whether a browser answers",
              cold["backend"] is NSNull && cold["hint"] as? String == Browser.hostHint
                && (warm["backend"] as? [String: Any])?["name"] as? String == "Chrome"
                && (warm["heldTabs"] as? [Any])?.isEmpty == true && (warm["extensionHosts"] as? [Any])?.isEmpty == true
                && (warm["plugin"] as? String)?.hasSuffix("/26.1120") == true
                && JSON.dumps(warm["policy"]) == "{\"deny\": [\"bank.example\"], \"enabled\": true, \"mode\": \"allowlist\", "
                    + "\"read\": [\"github.com\"], \"write\": [\"example.org\"]}", JSON.dumps(warm))

        var asks = 0
        Dialog.consoleBundles = { [] }
        Dialog.systemDialog = { _, _, _ in asks += 1; return .temporary }
        (tools, browser) = try service(["mode": "ask", "approvals": ["persist": false]], ["tabs": [tabs]])
        let answered = tools.handleToolCall("browser_tab_context", ["tab_id": "8"])
        let again = tools.handleToolCall("browser_tab_context", ["tab_id": "8"])
        DebugDump.noDialog()
        check("in ask mode the user is asked about a tab's site once, and the audit log has the answer",
              !failed(answered) && !failed(again) && asks == 1
                && records(log).first == "{\"answer\": \"temporary\", \"event\": \"approval\", "
                    + "\"target\": \"browser:read:news.example.com\"}", records(log).joined(separator: "\n"))

        let nowhere = "/nonexistent/codex-browser-use"
        let folders = [DebugDump.folder("/tmp/codex-browser-use"), DebugDump.folder("/private/tmp/codex-browser-use/"),
                       DebugDump.folder("/TMP/Codex-Browser-Use/."), DebugDump.folder(nil), DebugDump.folder("")]
        _ = DebugDump.listedBrowser(["sockets": "/tmp/codex-browser-use"], for: tools)
        check("a dump never looks in the folder real hosts are in, and never starts a kernel",
              folders.allSatisfy { $0 == nowhere } && DebugDump.folder(scratch) == scratch
                && Browser.socketDirectory == nowhere && (try? HostClient.startKernel(nil)) == nil,
              folders.joined(separator: " "))
    }
}
