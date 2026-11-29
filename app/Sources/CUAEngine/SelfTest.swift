import Foundation

/// The engine's own logic, checked without the service: `cua --selftest`. It works
/// in a scratch state folder of its own and removes it when done.
enum SelfTest {
    static var failures = 0

    static func check(_ label: String, _ passed: Bool, _ detail: @autoclosure () -> String = "") {
        if passed {
            Terminal.out("PASS \(label)")
        } else {
            failures += 1
            let shown = detail()
            Terminal.out("FAIL \(label)" + (shown.isEmpty ? "" : "\n     \(shown)"))
        }
    }

    static func denial(_ run: () throws -> String) -> String? {
        do { _ = try run(); return nil } catch EngineError.denied(let why) { return why } catch { return nil }
    }

    private static func fatal(_ stored: Any?) -> Bool {
        do { _ = try Policy.from(stored); return false } catch EngineError.fatal { return true } catch { return false }
    }

    static func run() -> Int32 {
        failures = 0
        let scratch = NSTemporaryDirectory() + "cua-selftest-\(getpid())"
        let files = FileManager.default
        try? files.createDirectory(atPath: scratch + "/codex", withIntermediateDirectories: true)
        defer { try? files.removeItem(atPath: scratch) }
        setenv("CUA_MCP_STATE_DIR", scratch + "/state", 1)
        setenv("CUA_MCP_POLICY", scratch + "/state/policy.json", 1)
        setenv("CODEX_HOME", scratch + "/codex", 1)
        unsetenv("CUA_SHIM_DIR")
        let lockPath = ApprovalLock.path
        ApprovalLock.path = scratch + "/approval.lock"
        defer { ApprovalLock.path = lockPath }
        // Nothing here may put a dialog on the screen: until a check says otherwise
        // there is no console to ask and the system dialog cannot be shown.
        DebugDump.noDialog()
        setenv("CUA_DAEMON_IDLE", "30", 1)
        // Nor may a check depend on the app these checks were started from: until a
        // check says otherwise every process is a child of launchd and in no bundle.
        Hosts.lookup = { _ in (parent: 1, path: nil) }

        json()
        files_()
        launchAgent(scratch)
        policy()
        authorization(scratch)
        stateText()
        stateTextNarrow()
        hints()
        screenshots(scratch)
        nodeRepl()
        shim(scratch)
        audit(scratch)
        rendering(scratch)
        orderedJSON()
        policyFile()
        dialog(scratch)
        asking(scratch)
        do { try tools(scratch) } catch { check("the tools can be run against a list", false, "\(error)") }
        browser(scratch)
        typing()
        commandLine()
        stdio()
        daemon()
        manage(scratch)
        vendor(scratch)
        noStandIn(scratch)
        http(scratch)
        hosts(scratch)

        Terminal.out(failures == 0 ? "\nall checks passed" : "\n\(failures) check(s) failed")
        return failures == 0 ? 0 : 1
    }

    private static func json() {
        let value: [String: Any] = ["b": true, "a": 1, "c": [1.5, NSNull(), "é\n"], "d": [String: Any]()]
        check("JSON is written the way Python's json.dumps writes it",
              JSON.dumps(value) == #"{"a": 1, "b": true, "c": [1.5, null, "é\n"], "d": {}}"#, JSON.dumps(value))
        check("non-ASCII is escaped on request",
              JSON.dumps("é😀", ensureASCII: true) == #""\u00e9\ud83d\ude00""#, JSON.dumps("é😀", ensureASCII: true))
        check("an indented object reads like json.dumps(indent=2)",
              JSON.dumps(["a": [1, 2], "b": [String: Any]()] as [String: Any], indent: 2)
                == "{\n  \"a\": [\n    1,\n    2\n  ],\n  \"b\": {}\n}")
        let parsed = JSON.parse(#"{"flag": true, "count": 1, "ratio": 1.0}"#) as? [String: Any] ?? [:]
        var kinds: [String] = []
        for key in ["flag", "count", "ratio"] {
            switch JSON.kind(parsed[key]) {
            case .bool: kinds.append("bool")
            case .int: kinds.append("int")
            case .double: kinds.append("double")
            default: kinds.append("other")
            }
        }
        check("true, 1 and 1.0 are told apart", kinds == ["bool", "int", "double"], kinds.joined(separator: " "))
    }

    private static func files_() {
        check("a plain path needs no quoting", shellQuoted("/usr/bin/cua-1.0") == "/usr/bin/cua-1.0")
        check("a path with a space or a quote is quoted like shlex.quote",
              shellQuoted("/a b/it's") == "'/a b/it'\"'\"'s'", shellQuoted("/a b/it's"))
        let body = Guard.wrapperBody(["/Apps/CUA Console.app/Contents/MacOS/cua"])
        check("the generated codex hands everything to this program",
              body.hasPrefix("#!/bin/bash\n")
                && body.hasSuffix("exec '/Apps/CUA Console.app/Contents/MacOS/cua' \"$@\"\n"), body)
        let folder = Guard.shimDir()
        let written = folder.flatMap { Files.text($0 + "/codex") }
        check("it is written beside the state, executable",
              Guard.shimEntry().map { written == Guard.wrapperBody($0) } == true
                && folder.map { FileManager.default.isExecutableFile(atPath: $0 + "/codex") } == true,
              written ?? "(nothing written)")
        let toml = """
            model = "gpt-x" # the model
            approval_policy = 'never'
            model_context_window = 200000
            [features]
            web = true
            [projects."/Users/me/a b"]
            trust_level = "trusted"
            [[hooks]]
            name = "ignored"
            """
        let path = NSTemporaryDirectory() + "cua-selftest-\(getpid())/config.toml"
        try? toml.write(toFile: path, atomically: true, encoding: .utf8)
        let read = Toml.read(path)
        check("config.toml is read as far as it is needed",
              read["model"] as? String == "gpt-x" && read["approval_policy"] as? String == "never"
                && (read["model_context_window"] as? Int) == 200_000
                && (read["features"] as? [String: Any])?["web"] as? Bool == true
                && ((read["projects"] as? [String: Any])?["/Users/me/a b"] as? [String: Any])?["trust_level"]
                    as? String == "trusted", JSON.dumps(read))
    }

    private static func launchAgent(_ scratch: String) {
        let text = Guard.agentPlistText()
        let parsed = try? PropertyListSerialization.propertyList(from: Data(text.utf8), format: nil) as? NSDictionary
        check("the LaunchAgent plist reads back as the agent it describes",
              parsed?.isEqual(to: Guard.agentPlist()) == true, text)
        let env = Guard.agentPlist()["EnvironmentVariables"] as? [String: String] ?? [:]
        check("the service's PATH is the stand-in's folder and a fixed base, never the caller's",
              env["PATH"] == Config.stateDir() + "/bin:" + Guard.serviceBasePath, env["PATH"] ?? "(none)")
        // Under a HOME of its own, so that `~` lands in the scratch folder.
        let home = Config.environment["HOME"]
        setenv("HOME", scratch + "/home", 1)
        setenv("CUA_MCP_STATE_DIR", "~/a//b/", 1)
        let spelled = Config.stateDir()
        setenv("CUA_MCP_STATE_DIR", scratch + "/state", 1)
        if let home { setenv("HOME", home, 1) } else { unsetenv("HOME") }
        check("a state folder is taken as it is spelled, so both engines write the same paths",
              spelled == scratch + "/home/a//b/" && Config.join(spelled, "bin") == scratch + "/home/a//b/bin"
                && Config.isDirectory(spelled), spelled)
        let printed = "gui/501/x = {\n\tactive count = 0\n\tstate = not running\n\n\tendpoints = {\n\t\tstate = active\n\t}\n}\n"
        check("launchd's word for the job is read from what it prints",
              Guard.state(in: printed) == "not running" && Guard.state(in: "nothing") == nil,
              Guard.state(in: printed) ?? "(none)")
        check("the service is started on demand and never as anyone's child",
              text.contains("<key>RunAtLoad</key>\n\t<false/>") && text.contains("<key>KeepAlive</key>\n\t<false/>"))

        // A process whose arguments hold the words looked for, and one whose arguments hold
        // the pattern, as another `pgrep` asking the same would. Neither does anything.
        let sought = scratch + "/Made Up (1)+[x].app/Contents/MacOS"
        let asked = Guard.processPattern(sought)
        func idle(_ argument: String) -> Process? {
            let process = Process()
            process.executableURL = URL(fileURLWithPath: "/bin/sh")
            process.arguments = ["-c", "read line; :", "sh", argument]
            process.standardInput = Pipe()
            process.standardOutput = FileHandle.nullDevice
            process.standardError = FileHandle.nullDevice
            return (try? process.run()) == nil ? nil : process
        }
        func found(_ pattern: String) -> [Int32] {
            (Shell.run([Guard.pgrep, "-f", pattern], timeout: 10)?.out ?? "")
                .split(whereSeparator: \.isWhitespace).compactMap { Int32($0) }
        }
        let asker = idle(asked)
        usleep(200_000)
        let nobody = found(asked)
        let runner = idle(sought)
        usleep(200_000)
        let somebody = found(asked)
        [asker, runner].forEach { $0?.terminate() }
        check("a process is found by the words in its command line, and another one asking is not taken for it",
              asker != nil && runner != nil && nobody.isEmpty && somebody == [runner?.processIdentifier ?? -1]
                && Guard.processPattern("/a.b") == "[/]a\\.b" && Guard.processPattern("^x") == "\\^x",
              "\(asked): \(nobody) then \(somebody), with \(asker?.processIdentifier ?? -1) asking "
                + "and \(runner?.processIdentifier ?? -1) running")
    }

    private static func policy() {
        let defaults = try? Policy.from(nil)
        check("no policy file means allowlist mode with nothing allowed",
              defaults?.mode == "allowlist" && defaults?.allow.isEmpty == true && defaults?.screenshotsKeep == 50)
        check("a mode that does not exist stops the engine", fatal(["mode": "anything"]))
        check("so does a screenshots_keep that is not a count",
              fatal(["screenshots_keep": true]) && fatal(["screenshots_keep": -1]) && fatal(["screenshots_keep": "5"]))
        check("so does a browser section of the wrong shape",
              fatal(["browser": ["x"]]) && fatal(["browser": NSNull()])
                && fatal(["browser": ["deny": "github.com"]]) && fatal(["browser": ["deny": ""]])
                && fatal(["browser": ["read": 0]]) && fatal(["browser": ["write": false]])
                && fatal(["browser": ["deny": NSNull()]]))
        check("so does an approvals section of the wrong shape",
              fatal(["approvals": 5]) && fatal(["approvals": NSNull()])
                && fatal(["approvals": ["timeout": "soon"]]) && fatal(["approvals": ["timeout": "30"]])
                && fatal(["approvals": ["timeout": 30.0]]) && fatal(["approvals": ["timeout": true]])
                && fatal(["approvals": ["temporary_minutes": false]])
                && fatal(["approvals": ["persist": 0]]) && fatal(["approvals": ["persist": "false"]])
                && fatal(["approvals": ["persist": NSNull()]]))
        check("so does an audit section of the wrong shape",
              fatal(["audit": 5]) && fatal(["audit": NSNull()]) && fatal(["audit": []])
                && fatal(["audit": ["path": 7]]) && fatal(["audit": ["path": true]])
                && fatal(["audit": ["enabled": "false"]]) && fatal(["audit": ["enabled": 0]])
                && fatal(["audit": ["enabled": NSNull()]]))
        let browser = try? Policy.from(["browser": ["deny": ["GitHub.com", "https://Example.org/x", "github.com.",
                                                             ".sub.example", "..GitHub.com.", ""]]])
        check("hosts are kept lower-case, bare (leading and trailing dots stripped) and once",
              browser?.browserDeny == ["github.com", "example.org", "sub.example"], "\(browser?.browserDeny ?? [])")
        check("an unreadable or unmatchable entry in browser.read/write/deny stops the engine",
              fatal(["browser": ["read": ["github.com/x"]]])
                && fatal(["browser": ["write": ["localhost:3000"]]])
                && fatal(["browser": ["deny": ["http://[::1/"]]])
                && fatal(["browser": ["deny": ["ｂａｎｋ.example"]]])
                && fatal(["browser": ["deny": ["*..x.example"]]])
                && fatal(["browser": ["deny": ["."]]])
                && fatal(["browser": ["deny": ["..."]]])
                && fatal(["browser": ["read": [5]]]))
        let approvals = try? Policy.from(["approvals": ["timeout": 5, "temporary_minutes": 99999, "persist": false]])
        check("approval times stay within their bounds",
              approvals?.approvalsTimeout == 10 && approvals?.temporaryMinutes == 1440
                && approvals?.approvalsPersist == false)
        check("an unknown screenshot mode falls back to image",
              (try? Policy.from(["screenshots": "video"]))?.screenshots == "image")
    }

    private static func authorization(_ scratch: String) {
        let textEdit = Target(bundleID: "com.apple.TextEdit", displayName: "TextEdit",
                              appPath: "/System/Applications/TextEdit.app", risk: nil, warning: nil)
        let console = Target(bundleID: Config.consoleBundleID, displayName: "CUA Console",
                             appPath: "/Applications/CUA Console.app", risk: nil, warning: nil)
        func policy(_ stored: [String: Any]) -> Policy { (try? Policy.from(stored)) ?? Policy() }
        func decide(_ stored: [String: Any], _ target: Target, _ app: String? = nil) -> String? {
            var held = policy(stored)
            return try? Authorization.authorize(&held, target, app ?? target.bundleID, hosts: [])
        }
        func refusal(_ stored: [String: Any]) -> String? {
            var held = policy(stored)
            return denial { try Authorization.authorize(&held, textEdit, "TextEdit", hosts: []) }
        }

        check("allowlist mode refuses an app that is not listed",
              refusal([:])?.contains("is in allowlist mode") == true)
        check("an allowed app is granted by its path",
              decide(["allow": ["com.apple.textedit"]], textEdit) == "/System/Applications/TextEdit.app")
        check("the display name allows it too", decide(["allow": ["textedit"]], textEdit) != nil)
        check("open mode grants what is not denied", decide(["mode": "open"], textEdit) != nil)
        check("the deny list beats the allow list and open mode",
              decide(["mode": "open", "allow": ["TextEdit"], "deny": ["TextEdit"]], textEdit) == nil)
        check("the console app is refused whatever the policy says",
              decide(["mode": "open", "allow": [Config.consoleBundleID]], console) == nil
                && decide(["mode": "open"], Target(bundleID: "", displayName: "x", appPath: nil, risk: nil,
                                                   warning: nil), Config.consoleBundleID) == nil)
        let asked = refusal(["mode": "ask"])
        check("ask mode with no way to ask is a no",
              asked?.contains("could not show an approval dialog here") == true, asked ?? "(granted)")

        let approvals = Config.approvalsPath()
        let later = Date().timeIntervalSince1970 + 600, earlier = Date().timeIntervalSince1970 - 600
        try? JSON.dumps([Config.consoleBundleID: ["until": later]]).write(toFile: approvals, atomically: true, encoding: .utf8)
        var wideOpen = policy(["mode": "open", "allow": [Config.consoleBundleID]])
        wideOpen.sessionApprovals[Config.consoleBundleID] = "accepted"
        let consoleRefusal = denial { try Authorization.authorize(&wideOpen, console, "CUA Console", hosts: []) }
        check("open mode, the allow list and an approval together do not open the console app",
              consoleRefusal?.contains("never drives it") == true, consoleRefusal ?? "(granted)")
        try? JSON.dumps(["com.apple.TextEdit": ["until": later]]).write(toFile: approvals, atomically: true, encoding: .utf8)
        check("an approval still in force is honoured", decide(["mode": "ask"], textEdit) != nil)
        try? JSON.dumps(["com.apple.TextEdit": ["until": earlier]]).write(toFile: approvals, atomically: true, encoding: .utf8)
        check("an expired one is not", decide(["mode": "ask"], textEdit) == nil)
        try? JSON.dumps(["com.apple.TextEdit": "accepted"]).write(toFile: approvals, atomically: true, encoding: .utf8)
        check("an always-allow left in approvals.json by an earlier version is not honoured",
              decide(["mode": "ask"], textEdit) == nil && Approvals.load()["com.apple.TextEdit"] == nil)
        try? FileManager.default.removeItem(atPath: approvals)

        func lock(_ pid: Int32, until: TimeInterval) {
            try? JSON.dumps(["pid": Int(pid), "until": until]).write(toFile: ApprovalLock.path, atomically: true, encoding: .utf8)
        }
        lock(getppid(), until: later)
        let waiting = refusal(["mode": "open"])
        check("nothing runs while another process shows an approval dialog",
              waiting?.contains("An approval dialog is waiting") == true, waiting ?? "(granted)")
        lock(getppid(), until: earlier)
        check("a lock past its time is ignored", decide(["mode": "open"], textEdit) != nil)
        lock(getpid(), until: later)
        check("so is this process's own", decide(["mode": "open"], textEdit) != nil)
        lock(999_999, until: later)
        check("and one whose holder is gone", decide(["mode": "open"], textEdit) != nil)
        try? FileManager.default.removeItem(atPath: ApprovalLock.path)

        let deny = policy(["browser": ["deny": ["bank.example", "*.internal"]]])
        check("a denied site covers its subdomains, however the host is spelled",
              Authorization.deniedHosts(deny, ["Login.Bank.Example.", "ok.example", "a.internal"])
                == ["a.internal", "login.bank.example"],
              "\(Authorization.deniedHosts(deny, ["Login.Bank.Example.", "ok.example", "a.internal"]))")
        check("without a deny list no host is refused", Authorization.deniedHosts(policy([:]), ["bank.example"]).isEmpty)
        check("an app on screen_deny gets no screenshot",
              Authorization.screenshotMode(policy(["screen_deny": ["TextEdit"]]), textEdit) == "off"
                && Authorization.screenshotMode(policy(["screenshots": "text"]), textEdit) == "text")
        let nfd = Target(bundleID: "e\u{0301}", displayName: "x", appPath: nil, risk: nil, warning: nil)
        let sigma = Target(bundleID: "\u{039F}\u{0394}\u{039F}\u{03A3}", displayName: "x", appPath: nil, risk: nil, warning: nil)
        check("app name matching compares Unicode scalars and uses Python's lower-casing",
              decide(["allow": ["\u{00E9}"]], nfd, "x") == nil
                && decide(["allow": ["\u{03BF}\u{03B4}\u{03BF}\u{03C2}"]], sigma, "x") != nil
                && decide(["allow": ["\u{03BF}\u{03B4}\u{03BF}\u{03C3}"]], sigma, "x") == nil
                && decide(["allow": ["\u{FEFF}TextEdit"]], textEdit, "TextEdit") == nil
                && Authorization.deniedHosts(deny, ["\u{FEFF}bank.example", "[\u{0301}::1]"]).isEmpty)
    }

    private static func stateText() {
        let focused = "The focused UI element is ", area = "2 text area (settable) ID: First Text View, Value: "
        let cases: [(String, String, String)] = [
            ("a value with line breaks stays on its node's line",
             "Window: \"a.txt\", App: TextEdit.\n0 window a.txt\n\t1 scroll area\n\t\t\(area)line one\nline two\n"
                + "\t\t3 scroll bar 0\n4 menu bar\n\t5 Help\n\n\(focused)\(area)line one\nline two",
             "Window: \"a.txt\", App: TextEdit.\n0 window a.txt\n\t1 scroll area\n\t\t\(area)line one\\nline two\n"
                + "\t\t3 scroll bar 0\n4 menu bar\n\t5 Help\n\n\(focused)\(area)line one\\nline two"),
            ("a line of the focused value that looks like a node is not taken for one",
             "Window: \"a.txt\", App: TextEdit.\n0 window a.txt\n\t\t\(area)buy\n3 apples\n\n\t\t3 scroll bar 0\n\n"
                + "\(focused)\(area)buy\n3 apples\n",
             "Window: \"a.txt\", App: TextEdit.\n0 window a.txt\n\t\t\(area)buy\\n3 apples\\n\n\t\t3 scroll bar 0\n\n"
                + "\(focused)\(area)buy\\n3 apples\\n"),
            ("a carriage return before the line break does not hide it",
             "0 window\n\t1 text a\r\nb\n\t2 Help", "0 window\n\t1 text a\r\\nb\n\t2 Help"),
            ("selected text keeps its own lines",
             "0 window x\n\t1 text a\nb\n\nSelected text: ```\nline two\n3 third\n```",
             "0 window x\n\t1 text a\\nb\n\nSelected text: ```\nline two\n3 third\n```"),
        ]
        for (label, sent, expected) in cases {
            let shown = StateText.oneLinePerNode(sent)
            check(label, shown == expected, JSON.dumps(shown))
        }
    }

    private static func stateTextNarrow() {
        let focused = "The focused UI element is "
        let deepTree = [
            "Window: \"HeaderOnly\", App: TextEdit.",
            "0 window HeaderOnly",
            "\t1 group Toolbar",
            "\t\t2 button Undo",
            "\t10 group Editor",
            "\t\t11 scroll area",
            "\t\t\t12 button Save",
            "\t\t\t\t13 static text SaveLabel",
            "\t\t\t14 button Cancel",
            "\t\t15 static text Value: 12",
            "20 menu bar",
            "\t21 menu item Café Éclair",
            "\t22 menu item Cafe\u{0301}",
            "",
            "\(focused)12 button FocusedOnly",
        ].joined(separator: "\n")

        check("narrowing with no query or limit returns the text byte-for-byte",
              StateText.narrowed(deepTree, query: nil, limit: nil) == deepTree
                && StateText.narrowed(deepTree, query: " \t\n ", limit: nil) == deepTree)

        let threeDown = StateText.narrowed(deepTree, query: "Save", limit: nil)
        let expectedThreeDown = [
            "Window: \"HeaderOnly\", App: TextEdit.",
            "0 window HeaderOnly",
            "\t10 group Editor",
            "\t\t11 scroll area",
            "\t\t\t12 button Save",
            "\t\t\t\t13 static text SaveLabel",
            "[query \"Save\": 2 of 12 elements match; shown with the elements they are inside]",
            "",
            "\(focused)12 button FocusedOnly",
        ].joined(separator: "\n")
        check("a match brings its ancestors without siblings; uppercase SAVE matches Save",
              threeDown == expectedThreeDown
                && StateText.narrowed(deepTree, query: "SAVE", limit: nil) == [
                    "Window: \"HeaderOnly\", App: TextEdit.",
                    "0 window HeaderOnly",
                    "\t10 group Editor",
                    "\t\t11 scroll area",
                    "\t\t\t12 button Save",
                    "\t\t\t\t13 static text SaveLabel",
                    "[query \"SAVE\": 2 of 12 elements match; shown with the elements they are inside]",
                    "",
                    "\(focused)12 button FocusedOnly",
                ].joined(separator: "\n"), JSON.dumps(threeDown))

        let exactThreeDownTree = [
            "0 window Root",
            "\t1 group SiblingBefore",
            "\t2 group Branch",
            "\t\t3 group InnerBefore",
            "\t\t4 group Inner",
            "\t\t\t5 button Target",
            "\t\t\t\t6 static text ChildOfTarget",
            "\t\t\t7 button SiblingAfter",
            "\t8 group SiblingEnd",
        ].joined(separator: "\n")
        let exactThreeDown = StateText.narrowed(exactThreeDownTree, query: "Target", limit: nil)
        let expectedExactThreeDown = [
            "0 window Root",
            "\t2 group Branch",
            "\t\t4 group Inner",
            "\t\t\t5 button Target",
            "\t\t\t\t6 static text ChildOfTarget",
            "[query \"Target\": 2 of 9 elements match; shown with the elements they are inside]",
        ].joined(separator: "\n")
        let leafOnlyTree = [
            "0 window Root",
            "\t1 group SiblingBefore",
            "\t2 group Branch",
            "\t\t3 group InnerBefore",
            "\t\t4 group Inner",
            "\t\t\t5 button ExactLeaf",
            "\t\t\t\t6 static text ChildDesc",
            "\t\t\t7 button SiblingAfter",
            "\t8 group SiblingEnd",
        ].joined(separator: "\n")
        let leafOnly = StateText.narrowed(leafOnlyTree, query: "ExactLeaf", limit: nil)
        let expectedLeafOnly = [
            "0 window Root",
            "\t2 group Branch",
            "\t\t4 group Inner",
            "\t\t\t5 button ExactLeaf",
            "[query \"ExactLeaf\": 1 of 9 elements match; shown with the elements they are inside]",
        ].joined(separator: "\n")
        check("a match three levels down brings exactly its three ancestors, not siblings or children",
              leafOnly == expectedLeafOnly && exactThreeDown == expectedExactThreeDown,
              JSON.dumps(leafOnly))

        let sharedTree = [
            "0 window Root",
            "\t1 group Panel",
            "\t\t2 button Alpha",
            "\t\t3 button Skip",
            "\t\t4 button AlphaTwo",
            "\t5 group Other",
            "\t\t6 button Beta",
        ].joined(separator: "\n")
        let shared = StateText.narrowed(sharedTree, query: "alpha", limit: nil)
        let expectedShared = [
            "0 window Root",
            "\t1 group Panel",
            "\t\t2 button Alpha",
            "\t\t4 button AlphaTwo",
            "[query \"alpha\": 2 of 7 elements match; shown with the elements they are inside]",
        ].joined(separator: "\n")
        check("two matches sharing an ancestor show it once, in tree order with original indices",
              shared == expectedShared, JSON.dumps(shared))

        let composed = StateText.narrowed(deepTree, query: "\u{00E9}", limit: nil)
        let expectedComposed = [
            "Window: \"HeaderOnly\", App: TextEdit.",
            "20 menu bar",
            "\t21 menu item Café Éclair",
            "[query \"\\u00e9\": 1 of 12 elements match; shown with the elements they are inside]",
            "",
            "\(focused)12 button FocusedOnly",
        ].joined(separator: "\n")
        let composedUpper = StateText.narrowed(deepTree, query: "\u{00E9}clair", limit: nil)
        let expectedComposedUpper = [
            "Window: \"HeaderOnly\", App: TextEdit.",
            "20 menu bar",
            "\t21 menu item Café Éclair",
            "[query \"\\u00e9clair\": 1 of 12 elements match; shown with the elements they are inside]",
            "",
            "\(focused)12 button FocusedOnly",
        ].joined(separator: "\n")
        let decomposed = StateText.narrowed(deepTree, query: "e\u{0301}", limit: nil)
        let expectedDecomposed = [
            "Window: \"HeaderOnly\", App: TextEdit.",
            "20 menu bar",
            "\t22 menu item Cafe\u{0301}",
            "[query \"e\\u0301\": 1 of 12 elements match; shown with the elements they are inside]",
            "",
            "\(focused)12 button FocusedOnly",
        ].joined(separator: "\n")
        check("non-ASCII matching compares Unicode scalars: composed é finds É and not decomposed e+combining",
              composed == expectedComposed && composedUpper == expectedComposedUpper && decomposed == expectedDecomposed,
              JSON.dumps(composed) + " | " + JSON.dumps(decomposed))

        let byValue12 = StateText.narrowed(deepTree, query: "12", limit: nil)
        let expectedByValue12 = [
            "Window: \"HeaderOnly\", App: TextEdit.",
            "0 window HeaderOnly",
            "\t10 group Editor",
            "\t\t15 static text Value: 12",
            "[query \"12\": 1 of 12 elements match; shown with the elements they are inside]",
            "",
            "\(focused)12 button FocusedOnly",
        ].joined(separator: "\n")
        let headerMiss = StateText.narrowed(deepTree, query: "HeaderOnly", limit: nil)
        let expectedHeaderMiss = [
            "Window: \"HeaderOnly\", App: TextEdit.",
            "0 window HeaderOnly",
            "[query \"HeaderOnly\": 1 of 12 elements match; shown with the elements they are inside]",
            "",
            "\(focused)12 button FocusedOnly",
        ].joined(separator: "\n")
        let headerOnlyTree = [
            "Window: \"BannerTitle\", App: TextEdit.",
            "0 window Doc",
            "\t1 button OK",
            "",
            "\(focused)1 button FocusedWord",
        ].joined(separator: "\n")
        let bannerMiss = StateText.narrowed(headerOnlyTree, query: "BannerTitle", limit: nil)
        let focusedMiss = StateText.narrowed(headerOnlyTree, query: "FocusedWord", limit: nil)
        check("indices, headers and focused-element lines are not searched, and lines around stay in place",
              byValue12 == expectedByValue12 && headerMiss == expectedHeaderMiss
                && bannerMiss == "Window: \"BannerTitle\", App: TextEdit.\n[query \"BannerTitle\": none of 2 elements match]\n\n\(focused)1 button FocusedWord"
                && focusedMiss == "Window: \"BannerTitle\", App: TextEdit.\n[query \"FocusedWord\": none of 2 elements match]\n\n\(focused)1 button FocusedWord",
              JSON.dumps(byValue12) + " | " + JSON.dumps(bannerMiss))

        let multilineRaw = "Window: \"m.txt\", App: TextEdit.\n0 window m.txt\n\t1 text area Value: first line\nsecond line\n\t2 button Done\n\n\(focused)1 text area Value: first line\nsecond line"
        let multilineFlat = StateText.oneLinePerNode(multilineRaw)
        let multilineFound = StateText.narrowed(multilineFlat, query: "second line", limit: nil)
        let expectedMultiline = [
            "Window: \"m.txt\", App: TextEdit.",
            "0 window m.txt",
            "\t1 text area Value: first line\\nsecond line",
            "[query \"second line\": 1 of 3 elements match; shown with the elements they are inside]",
            "",
            "\(focused)1 text area Value: first line\\nsecond line",
        ].joined(separator: "\n")
        check("a value that held a line break matches as one line after oneLinePerNode",
              multilineFound == expectedMultiline, JSON.dumps(multilineFound))

        let selectedFooterTree = [
            "There has been no change in the accessibility tree for Window: \"x\".",
            "Selected:",
            "\t58 row (selected)",
            "",
            "Note: Pay special attention to the content selected by the user.",
        ].joined(separator: "\n")
        let selectedFooterMiss = StateText.narrowed(selectedFooterTree, query: "row", limit: nil)
        check("lines after Selected: are not treated as nodes when no node precedes them",
              selectedFooterMiss == [
                "There has been no change in the accessibility tree for Window: \"x\".",
                "[query \"row\": none of 0 elements match]",
                "Selected:",
                "\t58 row (selected)",
                "",
                "Note: Pay special attention to the content selected by the user.",
              ].joined(separator: "\n"), JSON.dumps(selectedFooterMiss))

        let limitedAlone = StateText.narrowed(sharedTree, query: nil, limit: 3)
        let expectedLimitedAlone = [
            "0 window Root",
            "\t1 group Panel",
            "\t\t2 button Alpha",
            "[3 of 7 elements shown; raise max_elements or narrow the query for the rest]",
        ].joined(separator: "\n")
        let limitedWithQuery = StateText.narrowed(sharedTree, query: "alpha", limit: 3)
        let expectedLimitedWithQuery = [
            "0 window Root",
            "\t1 group Panel",
            "\t\t2 button Alpha",
            "[query \"alpha\": 2 of 7 elements match; shown with the elements they are inside]",
            "[3 of 4 elements shown; raise max_elements or narrow the query for the rest]",
        ].joined(separator: "\n")
        check("max_elements caps the count alone and with a query, and emits no limit note when nothing is cut",
              limitedAlone == expectedLimitedAlone
                && limitedWithQuery == expectedLimitedWithQuery
                && StateText.narrowed(sharedTree, query: nil, limit: 7) == sharedTree
                && StateText.narrowed(sharedTree, query: nil, limit: 50) == sharedTree
                && StateText.narrowed(sharedTree, query: "alpha", limit: 4) == expectedShared
                && StateText.narrowed(sharedTree, query: "alpha", limit: 20) == expectedShared,
              JSON.dumps(limitedWithQuery))

        let trickyQuery = "a\"b\\c\nd"
        let trickyResult = StateText.narrowed(sharedTree, query: trickyQuery, limit: nil)
        check("a query with a quote, backslash and line break is echoed on one JSON-escaped line",
              trickyResult == "[query \"a\\\"b\\\\c\\nd\": none of 7 elements match]"
                && !trickyResult.contains("\n"), JSON.dumps(trickyResult))

        func badArgs(_ args: [String: Any]) -> String? {
            do { _ = try StateText.parseNarrowing(args); return nil } catch EngineError.runtime(let why) { return why } catch { return nil }
        }
        let ok200 = String(repeating: "a", count: 200)
        let bad201 = String(repeating: "a", count: 201)
        let badDecomposed202 = String(repeating: "e\u{0301}", count: 101)
        check("parseNarrowing accepts valid query/max_elements and rejects invalid shapes and bounds",
              badArgs(["query": ok200, "max_elements": 1]) == nil
                && badArgs(["query": "   ", "max_elements": NSNull()]) == nil
                && badArgs(["query": bad201])?.contains("query") == true
                && badArgs(["query": badDecomposed202])?.contains("query") == true
                && badArgs(["query": 42])?.contains("query") == true
                && badArgs(["query": true])?.contains("query") == true
                && badArgs(["max_elements": 0])?.contains("max_elements") == true
                && badArgs(["max_elements": -1])?.contains("max_elements") == true
                && badArgs(["max_elements": 1.5])?.contains("max_elements") == true
                && badArgs(["max_elements": "3"])?.contains("max_elements") == true
                && badArgs(["max_elements": true])?.contains("max_elements") == true)
    }

    private static func hints() {
        let rows: [(String, String, Any?, String)] = [
            ("cannotClickOffscreenElement",
             "-10005 cannotClickOffscreenElement", "TextEdit",
             "Hint: That element is outside the visible part of the window. Click it by its x and y in the screenshot instead of by element_index.\nNext: get_app_state {\"app\": \"TextEdit\"}"),
            ("frontmostApplicationChanged",
             "Action failed: frontmostApplicationChanged while clicking", "TextEdit",
             "Hint: Another app came to the front while this ran. Call focus_app for this app, then read its state before acting again."),
            ("an app that is not there, as the service says it",
             "Computer Use service could not resolve app 'Nope': Invalid app: Nope", nil,
             "Hint: No app matched that name. Use a bundle identifier from list_apps.\nNext: list_apps {}"),
            ("an index that is gone",
             "-10005: 99999 is an invalid element ID", "TextEdit",
             "Hint: No element has that index now. Indices change with every read: read the state and use one from that answer.\nNext: get_app_state {\"app\": \"TextEdit\"}"),
            ("keyPressIncludedNoNonModifierKeys",
             "keyPressIncludedNoNonModifierKeys", "TextEdit",
             "Hint: A key press needs one key that is not a modifier, as in super+a."),
            ("keyNotFound",
             "keyNotFound(\"Shift\")", "TextEdit",
             "Hint: The service does not know that key name. Names are xdotool's: Shift_L, not Shift."),
            ("-10009",
             "permissions are not granted (-10009)", "TextEdit",
             "Hint: The service lacks Accessibility or Screen Recording permission. Only the user can grant them, in System Settings: tell them."),
            ("permissions are not granted",
             "Screen Recording permissions are not granted", nil,
             "Hint: The service lacks Accessibility or Screen Recording permission. Only the user can grant them, in System Settings: tell them."),
            ("node_repl exited before answering",
             "node_repl eval error: {\"message\": \"node_repl exited before answering\"}", "com.apple.TextEdit",
             "Hint: The action may have been carried out before the connection was lost. Read the state before doing it again.\nNext: get_app_state {\"app\": \"com.apple.TextEdit\"}"),
            ("the helper, with its code",
             "-10005 codex app-server exited", "TextEdit",
             "Hint: The service could not start its helper. Have `cua --preflight` run and report what it says.\nNext: computer_use_status {}"),
            ("codex app-server exited",
             "helper failed: codex app-server exited unexpectedly", nil,
             "Hint: The service could not start its helper. Have `cua --preflight` run and report what it says.\nNext: computer_use_status {}"),
        ]
        for (label, message, app, expected) in rows {
            let got = Hints.text(for: message, app: app)
            check("hint for \(label) matches the table", got == expected, got ?? "(nil)")
        }

        let firstWins = Hints.text(for: "frontmostApplicationChanged, then Invalid app: x", app: "TextEdit")
        let offscreenOver10005 = Hints.text(for: "-10005 cannotClickOffscreenElement", app: "TextEdit")
        check("a message matching two rows gets the first",
              firstWins == "Hint: Another app came to the front while this ran. Call focus_app for this app, then read its state before acting again."
                && offscreenOver10005?.hasPrefix("Hint: That element is outside the visible part of the window.") == true,
              "\(firstWins ?? "nil") | \(offscreenOver10005 ?? "nil")")

        check("an unknown error gets no hint",
              Hints.text(for: "element 5 is gone", app: "TextEdit") == nil
                && Hints.text(for: "", app: "TextEdit") == nil)

        // -10005 is the code of several failures, and "could not resolve app" is said of
        // a service that is not there as well: neither says what to do.
        check("a code or a wrapper that stands for several failures gets no hint by itself",
              Hints.text(for: "-10005 timeoutReached", app: "TextEdit") == nil
                && Hints.text(for: "Computer Use server error -10005", app: "TextEdit") == nil
                && Hints.text(for: "Computer Use service could not resolve app 'TextEdit': "
                              + "cua connect failed: connect ECONNREFUSED", app: "TextEdit") == nil
                && Hints.text(for: "Computer Use service could not resolve app 'x': Ambiguous app identifier 'x'. "
                              + "Use an app name or full app path.", app: "x") == nil)

        let noNextOffscreen = "Hint: That element is outside the visible part of the window. Click it by its x and y in the screenshot instead of by element_index."
        let noNextRepl = "Hint: The action may have been carried out before the connection was lost. Read the state before doing it again."
        check("state rows drop Next: when app is missing, non-string or empty",
              Hints.text(for: "cannotClickOffscreenElement", app: nil) == noNextOffscreen
                && Hints.text(for: "cannotClickOffscreenElement", app: 7) == noNextOffscreen
                && Hints.text(for: "cannotClickOffscreenElement", app: "") == noNextOffscreen
                && Hints.text(for: "cannotClickOffscreenElement", app: "   ") == noNextOffscreen
                && Hints.text(for: "node_repl exited before answering", app: nil) == noNextRepl
                && Hints.text(for: "node_repl exited before answering", app: true) == noNextRepl
                && Hints.text(for: "node_repl exited before answering", app: "") == noNextRepl)

        let trickyApp = "My \"App\"\ncafé"
        let trickyHint = Hints.text(for: "cannotClickOffscreenElement", app: trickyApp) ?? ""
        let trickyLines = PythonText.split(trickyHint, on: "\n")
        let nextPrefix = "Next: get_app_state "
        let jsonPart = trickyLines.count == 2 && PythonText.hasPrefix(trickyLines[1], nextPrefix)
            ? String(trickyLines[1].unicodeScalars.dropFirst(nextPrefix.unicodeScalars.count)) : ""
        let decodedApp = (JSON.object(jsonPart)?["app"] as? String)
        check("an app with a line break, quote and non-ASCII stays on one ASCII JSON line and decodes back to itself",
              trickyLines.count == 2 && jsonPart.unicodeScalars.allSatisfy(\.isASCII) && decodedApp == trickyApp,
              JSON.dumps(trickyHint))

        let alreadyWithNext = "-10005 cannotClickOffscreenElement\n" + (offscreenOver10005 ?? "")
        let alreadyWithoutNext = "cannotClickOffscreenElement\n" + noNextOffscreen
        let unrelatedHint = "cannotClickOffscreenElement\nHint: unrelated note"
        check("an error that already ends with a table hint is not given a second one",
              Hints.text(for: alreadyWithNext, app: "TextEdit") == nil
                && Hints.text(for: alreadyWithoutNext, app: "TextEdit") == nil
                && Hints.text(for: unrelatedHint, app: "TextEdit") == offscreenOver10005)
    }

    private static func screenshots(_ scratch: String) {
        check("an image is known by its first bytes, not by its name",
              Screenshots.mime(of: Data([0xFF, 0xD8, 0xFF, 0xE0])) == "image/jpeg"
                && Screenshots.mime(of: Data([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A])) == "image/png"
                && Screenshots.mime(of: Data("RIFF....WEBP".utf8)) == "image/webp"
                && Screenshots.mime(of: Data("GIF89a".utf8)) == "image/gif")
        check("only the names this engine gives a screenshot count as one",
              Screenshots.isSpilled("20261127-101500-123-get_app_state.jpg")
                && Screenshots.isSpilled("20261127-101500-get_app_state.png")
                && !Screenshots.isSpilled("notes.png") && !Screenshots.isSpilled("20261127-101500-.jpg")
                && !Screenshots.isSpilled("20261127-101500-x.txt"))
        let folder = Config.stateDir() + "/screenshots"
        try? FileManager.default.createDirectory(atPath: folder, withIntermediateDirectories: true)
        FileManager.default.createFile(atPath: folder + "/keep-me.png", contents: Data())
        for second in 10...14 {
            FileManager.default.createFile(atPath: folder + "/20260101-0000\(second)-000-get_app_state.jpg", contents: Data())
        }
        let jpeg = Data([0xFF, 0xD8, 0xFF, 0xE0, 0, 0])
        let block = Screenshots.spill(["type": "image", "data": jpeg.base64EncodedString(), "mimeType": "image/jpeg"],
                                      tool: "get_app_state", keep: 3)
        let path = (block["path"] as? String) ?? ""
        let left = ((try? FileManager.default.contentsOfDirectory(atPath: folder)) ?? []).sorted()
        check("a screenshot is written under the state folder and named for its tool",
              path.hasPrefix(folder + "/") && path.hasSuffix("-get_app_state.jpg") && Files.read(path) == jpeg, path)
        check("only the newest ones stay, and other files are left alone",
              left.count == 4 && left.contains("keep-me.png") && left.contains((path as NSString).lastPathComponent)
                && !left.contains("20260101-000010-000-get_app_state.jpg"), left.joined(separator: " "))
    }

    private static func nodeRepl() {
        let from = ["PATH": "/usr/bin", "CODEX_CLI_PATH": "/x/codex", "NODE_REPL_TRUSTED_SERVICES": "a",
                    "NODE_REPL_EXTRA": "1", "HOME": "/Users/me"]
        let env = NodeRepl.environment(from: from)
        check("node_repl is started without CODEX_CLI_PATH",
              env["CODEX_CLI_PATH"] == nil && env["PATH"] == "/usr/bin" && env["CODEX_HOME"] != nil)
        check("unless it is asked for",
              NodeRepl.environment(from: from.merging(["CUA_MCP_KEEP_CODEX_CLI": "1"]) { $1 })["CODEX_CLI_PATH"] != nil)
        let minimal = NodeRepl.environment(minimal: true, from: from)
        check("the fallback environment holds only what node_repl itself needs",
              Set(minimal.keys).isSubset(of: ["NODE_REPL_EXTRA", "NODE_REPL_NODE_PATH", "CODEX_HOME"])
                && minimal["NODE_REPL_EXTRA"] == "1", minimal.keys.sorted().joined(separator: " "))
        let source = NodeRepl.bridgeSource()
        check("the bridge carries the socket and the protocol version",
              !source.contains("\"__SOCKET_PATH__\"") && !source.contains("\"__API_VERSION__\"")
                && source.contains(JSON.literal(Config.apiVersion)) && source.contains(JSON.literal(Config.socketPath())))
        check("a kernel that died under the sandbox is told from other failures",
              NodeRepl.isSandboxFailure("kernel exited unexpectedly (code=71)") && !NodeRepl.isSandboxFailure("timed out"))
    }

    private static func shim(_ scratch: String) {
        let home = scratch + "/codex", secret = "selftest-secret-\(getpid())"
        try? #"{"tokens": {"access_token": "\#(secret)"}}"#.write(toFile: home + "/auth.json", atomically: true, encoding: .utf8)
        try? "model = \"gpt-x\"\n[features]\nweb = true\n".write(toFile: home + "/config.toml", atomically: true, encoding: .utf8)
        var said = ""
        for method in ["initialize", "getAuthStatus", "account/read", "configRequirements/read", "config/read"] {
            said += JSON.dumps(AppServerShim.handlers[method]?(nil) ?? [:]) + "\n"
        }
        let auth = AppServerShim.handlers["getAuthStatus"]?(["includeToken": true]) ?? [:]
        check("the stand-in has no token to give, even when asked for one",
              auth["authToken"] is NSNull && auth["authMethod"] as? String == "none")
        check("and no account", AppServerShim.handlers["account/read"]?(nil)["account"] is NSNull)
        check("nothing it says comes from auth.json", !said.contains(secret))
        let config = (AppServerShim.handlers["config/read"]?(nil)["config"] as? [String: Any]) ?? [:]
        check("config/read answers from the user's own config.toml",
              config["model"] as? String == "gpt-x" && config["sandbox_mode"] is NSNull
                && (config["features"] as? [String: Any])?["web"] as? Bool == true
                && (config["plugins"] as? [String: Any])?.isEmpty == true && config["tui"] is NSNull,
              JSON.dumps(config))
        let unknown = AppServerShim.respond("thread/start", 7, nil)
        check("a method it does not know is refused by name",
              ((unknown["error"] as? [String: Any])?["code"] as? Int) == -32601 && unknown["id"] as? Int == 7)
        AppServerShim.trace("initialize")
        let trace = Files.text(AppServerShim.tracePath()) ?? ""
        check("the trace holds method names and nothing else",
              trace.hasSuffix(" pid=\(getpid()) initialize\n") && trace.split(separator: " ").count == 3, trace)
    }

    private static func audit(_ scratch: String) {
        let path = scratch + "/audit.jsonl"
        let on = (try? Policy.from(["audit": ["path": path]])) ?? Policy()
        Audit.write(on, ["event": "refused", "tool": "get_app_state", "app": NSNull(), "reason": "é"])
        let line = Files.text(path) ?? ""
        check("an audit record is one line of JSON with sorted keys and the time in UTC",
              line.hasPrefix(#"{"app": null, "event": "refused", "reason": "é", "tool": "get_app_state", "ts": "20"#)
                && line.hasSuffix("Z\"}\n"), line)
        let off = (try? Policy.from(["audit": ["enabled": false, "path": path]])) ?? Policy()
        Audit.write(off, ["event": "refused"])
        check("nothing is written with the audit log turned off", Files.text(path) == line)
        let shared = scratch + "/shared.log", writers = DispatchGroup()
        for writer in 0..<8 {
            DispatchQueue.global().async(group: writers) {
                for line in 0..<100 { _ = Files.append("writer \(writer) line \(line)\n", to: shared) }
            }
        }
        writers.wait()
        let lines = (Files.text(shared) ?? "").split(separator: "\n")
        check("lines appended from several places at once all arrive whole",
              lines.count == 800 && lines.allSatisfy { $0.hasPrefix("writer ") && $0.split(separator: " ").count == 4 },
              "\(lines.count) lines")
    }

    private static func rendering(_ scratch: String) {
        let shot = scratch + "/shot.png"
        FileManager.default.createFile(atPath: shot, contents: Data([0xFF, 0xD8, 0xFF, 0xE0, 1, 2, 3]))
        let url = URL(fileURLWithPath: shot).absoluteString
        let chrome = Target(bundleID: "com.google.Chrome", displayName: "Google Chrome", appPath: nil, risk: nil, warning: nil)
        func service(_ stored: [String: Any]) -> Service? {
            try? JSON.dumps(stored).write(toFile: Config.policyPath(), atomically: true, encoding: .utf8)
            return try? Service()
        }
        func state(_ hosts: [String] = []) -> [String: Any] {
            ["skyshot": ["text": "0 window\n\t1 text a\nb", "screenshot": ["url": url], "observedHostnames": hosts,
                         "appSpecificInstructions": "Be gentle."] as [String: Any]]
        }
        func blocks(_ stored: [String: Any], _ hosts: [String] = []) -> [[String: Any]] {
            ((try? service(stored)?.renderState(chrome, state(hosts)))?["content"] as? [[String: Any]]) ?? []
        }
        let image = blocks(["mode": "open"])
        check("a state is its text, one node a line, under the app's own instructions",
              image.first?["text"] as? String
                == "<app_specific_instructions>\nBe gentle.\n</app_specific_instructions>\n0 window\n\t1 text a\\nb",
              JSON.dumps(image.first?["text"]))
        check("and its screenshot, with the type its bytes have",
              image.count == 2 && image[1]["type"] as? String == "image" && image[1]["mimeType"] as? String == "image/jpeg")
        let text = blocks(["mode": "open", "screenshots": "text"])
        check("text mode names the screenshot and does not carry it",
              text.count == 2 && text[1]["text"] as? String == "[screenshot: \(url)]")
        check("off, and an app on screen_deny, get none",
              blocks(["mode": "open", "screenshots": "off"]).count == 1
                && blocks(["mode": "open", "screen_deny": ["Google Chrome"]]).count == 1)
        let denied = service(["mode": "open", "browser": ["deny": ["bank.example"]]])
        var refusal = ""
        do { _ = try denied?.renderState(chrome, state(["www.bank.example"])) } catch { refusal = "\(error)" }
        check("a browser showing a denied site is not read at all",
              refusal.contains("is showing www.bank.example, which is on the browser deny list"), refusal)
        check("the same browser on another page is", blocks(["mode": "open", "browser": ["deny": ["bank.example"]]],
                                                              ["ok.example"]).count == 2)
        check("a policy file that cannot be used stops the engine",
              { try? "{not json".write(toFile: Config.policyPath(), atomically: true, encoding: .utf8)
                do { _ = try Service(); return false } catch EngineError.fatal { return true } catch { return false } }())
        try? FileManager.default.removeItem(atPath: Config.policyPath())
    }

    /// Without a stand-in identity (as when CUAConsole links CUAEngine), read-only
    /// reports never write `<state>/bin/codex`, and anything that would write the
    /// LaunchAgent or start/unload the service refuses before touching launchd.
    private static func noStandIn(_ scratch: String) {
        let keptStandIn = Guard.standIn
        let names = ["HOME", "CUA_MCP_STATE_DIR", "CUA_MCP_POLICY", "SKY_CUA_SERVICE_NATIVE_PIPE_PATH", "CUA_SHIM_DIR",
                     "CODEX_APP_PATH"]
        let keptEnv = names.map { ($0, Config.environment[$0]) }
        defer {
            Guard.standIn = keptStandIn
            for (name, value) in keptEnv {
                if let value { setenv(name, value, 1) } else { unsetenv(name) }
            }
        }
        let files = FileManager.default
        let root = scratch + "/no-standin"
        let home = root + "/home", state = root + "/state"
        let wrapper = state + "/bin/codex"
        setenv("HOME", home, 1)
        setenv("CUA_MCP_STATE_DIR", state, 1)
        setenv("CUA_MCP_POLICY", state + "/policy.json", 1)
        setenv("CODEX_APP_PATH", root + "/no-codex.app", 1)
        unsetenv("SKY_CUA_SERVICE_NATIVE_PIPE_PATH")
        unsetenv("CUA_SHIM_DIR")
        Guard.standIn = nil

        let dirMissing = Guard.shimDir()
        let installedMissing = Guard.agentInstalled()
        let statusMissing = Manage.run("status", input: nil)
        let pathsMissing = Manage.run("paths", input: nil)
        let vendorMissing = Vendor.manageReport()
        check("with no stand-in, read-only reports leave a missing codex wrapper missing",
              dirMissing == nil && !installedMissing && statusMissing.status == 0 && pathsMissing.status == 0
                && vendorMissing["home"] != nil && !files.fileExists(atPath: wrapper)
                && !files.fileExists(atPath: state + "/bin"),
              "dir=\(dirMissing ?? "nil") exists=\(files.fileExists(atPath: wrapper))")
        let noStandInHints = [Guard.fetchVendorHint(), Guard.noRuntimeHint(), Guard.runtimeMissing()]
        let noSrcMsg = Guard.noInstallSourceMessage(["node"])
        check("with no stand-in, runtime hints point to CUA Console's Runtime page and name no CLI command",
              noStandInHints.allSatisfy { $0 == Guard.consoleRuntimeHint }
                && !Guard.consoleRuntimeHint.contains("--fetch-vendor")
                && !Guard.consoleRuntimeHint.contains("--install-vendor")
                && !Guard.consoleRuntimeHint.contains("CUAConsole")
                && Guard.consoleRuntimeHint.contains("Runtime") && Guard.consoleRuntimeHint.contains("CUA Console")
                && (statusMissing.answer["vendorHint"] as? String) == Guard.consoleRuntimeHint
                && !noSrcMsg.contains("--fetch-vendor") && noSrcMsg.contains("Runtime page of CUA Console"),
              "\(Guard.fetchVendorHint()) | status=\(statusMissing.answer["vendorHint"] ?? "nil") | install=\(noSrcMsg)")

        // An existing wrapper with odd content must stay byte-identical, while
        // `agentInstalled()` still answers truthfully about a real engine's plist.
        let odd = Data("#!/bin/sh\n# odd stand-in sentinel 9f3c\nexec /nonexistent/python /nonexistent/cua.py \"$@\"\n".utf8)
        try? files.createDirectory(atPath: state + "/bin", withIntermediateDirectories: true)
        files.createFile(atPath: wrapper, contents: odd)
        let agents = home + "/Library/LaunchAgents"
        try? files.createDirectory(atPath: agents, withIntermediateDirectories: true)
        let plistPath = Guard.agentPlistPath()
        try? Guard.agentPlistText().write(toFile: plistPath, atomically: true, encoding: .utf8)

        let dirPresent = Guard.shimDir()
        let installedPresent = Guard.agentInstalled()
        let statusPresent = Manage.run("status", input: nil)
        let pathsPresent = Manage.run("paths", input: nil)
        let vendorPresent = Vendor.manageReport()
        check("with no stand-in, an existing wrapper stays byte-identical and agentInstalled stays truthful",
              dirPresent == state + "/bin" && installedPresent && statusPresent.status == 0
                && statusPresent.answer["launchAgent"] as? String == plistPath
                && pathsPresent.status == 0 && vendorPresent["home"] != nil
                && Files.read(wrapper) == odd,
              "dir=\(dirPresent ?? "nil") installed=\(installedPresent) same=\(Files.read(wrapper) == odd)")

        // Refusing install/start/uninstall before any launchctl call or file write.
        try? files.removeItem(atPath: plistPath)
        let legacyPlist = Guard.agentPlistPath(Guard.legacyAgentLabels[0])
        try? "<plist/>".write(toFile: legacyPlist, atomically: true, encoding: .utf8)
        let (instOK, instMsg) = Guard.installAgent()
        let (sockOK, sockMsg) = Guard.ensureSocket(wait: 1)
        let (kickOK, kickMsg) = Guard.kickstartAgent()
        let (startOK, startMsg) = Guard.startService()
        let (restartOK, restartMsg) = Guard.restartService(wait: 1)
        let (uninstOK, uninstMsg) = Guard.uninstallAgent()
        var preflightRefused = false
        do { _ = try Guard.preflight(wait: 1) } catch EngineError.fatal(let why) {
            preflightRefused = why.contains(Guard.noStandIn)
        } catch {}
        check("with no stand-in, installAgent and ensureSocket refuse before touching launchd or plists",
              !instOK && instMsg == Guard.noStandIn && !sockOK && sockMsg == Guard.noStandIn
                && !kickOK && kickMsg == Guard.noStandIn && !startOK && startMsg == Guard.noStandIn
                && !restartOK && restartMsg == Guard.noStandIn && !uninstOK && uninstMsg == Guard.noStandIn
                && preflightRefused && !files.fileExists(atPath: plistPath) && files.fileExists(atPath: legacyPlist)
                && Files.read(wrapper) == odd,
              "inst=(\(instOK), \(instMsg)) sock=(\(sockOK), \(sockMsg))")

        Guard.standIn = keptStandIn
        let dirRestored = Guard.shimDir()
        check("with the stand-in restored, the wrapper is written as before",
              dirRestored == state + "/bin"
                && keptStandIn.map { Files.text(wrapper) == Guard.wrapperBody($0) } == true,
              Files.text(wrapper) ?? "(none)")
    }
}
