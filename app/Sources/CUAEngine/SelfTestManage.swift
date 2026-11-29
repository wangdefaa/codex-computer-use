import Foundation

/// `--manage` and `--remove-agent` in `cua --selftest`: the console app's operations
/// on the scratch state folder, and the Python behaviours they repeat. Nothing here
/// unloads a LaunchAgent or deletes one: only what removing it would do is looked at.
extension SelfTest {
    static func manage(_ scratch: String) {
        pythonWays(scratch)
        managedPolicy(scratch)
        managedApprovals()
        managedPaths(scratch)
        removal(scratch)
    }

    private static func failure(_ run: () throws -> Any) -> String? {
        do { _ = try run(); return nil } catch { return Manage.message(error) }
    }

    private static func answer(_ operation: String, _ sent: String? = nil) -> (Int32, [String: Any]) {
        let (status, answer) = Manage.run(operation, input: sent.map { Data($0.utf8) })
        return (status, answer)
    }

    private static func put(_ text: String?, _ path: String) {
        try? FileManager.default.removeItem(atPath: path)
        if let text { FileManager.default.createFile(atPath: path, contents: Data(text.utf8)) }
    }

    private static func records(_ path: String) -> [[String: Any]] {
        (Files.text(path) ?? "").split(separator: "\n").compactMap { JSON.object(String($0)) }.map {
            $0.filter { $0.key != "ts" }
        }
    }

    // MARK: Python's ways

    private static func pythonWays(_ scratch: String) {
        let floats: [(Double, String)] = [
            (1.5, "1.5"), (100_000, "100000.0"), (1e16, "1e+16"), (1e15, "1000000000000000.0"), (0.0001, "0.0001"),
            (0.00001, "1e-05"), (-0.0, "-0.0"), (5e-324, "5e-324"), (1.7976931348623157e308, "1.7976931348623157e+308"),
            (0.1 + 0.2, "0.30000000000000004"), (123_456_789.125, "123456789.125"), (.infinity, "Infinity"),
        ]
        let wrong = floats.filter { Py.floatRepr($0.0) != $0.1 }
        check("a float is written as Python's repr writes it",
              wrong.isEmpty, wrong.map { "\($0.0) -> \(Py.floatRepr($0.0))" }.joined(separator: ", "))
        func loaded(_ text: String) -> String {
            do { return Py.dumps(try Py.loads(text)) } catch { return Manage.message(error) }
        }
        let numbers = loaded("[1.50, 1e5, -0, 1E2, 0.1e1, 1e400, -0.0, 12345678901234567890123]")
        check("numbers are read and written again as json.loads and json.dump do",
              numbers == "[\n  1.5,\n  100000.0,\n  0,\n  100.0,\n  1.0,\n  Infinity,\n  -0.0,\n  12345678901234567890123\n]",
              numbers)
        let broken: [(String, String)] = [
            ("", "Expecting value: line 1 column 1 (char 0)"),
            ("{\"a\": 1,}", "Expecting property name enclosed in double quotes: line 1 column 9 (char 8)"),
            ("[1,\n 2", "Expecting ',' delimiter: line 2 column 3 (char 6)"),
            ("{} x", "Extra data: line 1 column 4 (char 3)"),
            ("\"a\u{1}\"", "Invalid control character at: line 1 column 3 (char 2)"),
            ("\"\\x\"", "Invalid \\escape: line 1 column 2 (char 1)"),
            ("\"\\u12\"", "Invalid \\uXXXX escape: line 1 column 3 (char 2)"),
            ("\"abc", "Unterminated string starting at: line 1 column 1 (char 0)"),
            ("\u{FEFF}{}", "Unexpected UTF-8 BOM (decode using utf-8-sig): line 1 column 1 (char 0)"),
            ("{\"a\" 1}", "Expecting ':' delimiter: line 1 column 6 (char 5)"),
        ]
        let misread = broken.filter { loaded($0.0) != $0.1 }
        check("what is not JSON is described where and as Python describes it",
              misread.isEmpty, misread.map { "\($0.0) -> \(loaded($0.0))" }.joined(separator: " | "))
        check("a key written twice keeps its first place and its last value, and nothing else moves",
              loaded("{\"b\": 1, \"a\": 2, \"b\": 3}") == "{\n  \"b\": 3,\n  \"a\": 2\n}")
        check("sorted and ASCII, as the approvals file is written",
              (try? Py.dumps(Py.loads("{\"é\": 1, \"b\": {\"z\": [], \"a\": \"😀\"}}"), sortKeys: true, ensureASCII: true))
                == "{\n  \"b\": {\n    \"a\": \"\\ud83d\\ude00\",\n    \"z\": []\n  },\n  \"\\u00e9\": 1\n}")
        func decoded(_ bytes: [UInt8], escaping: Bool = false) -> String {
            do { return try Py.decodeUTF8(Data(bytes), escaping: escaping) } catch { return Manage.message(error) }
        }
        check("bytes that are not UTF-8 are named as Python's codec names them",
              decoded([0x7B, 0xFF]) == "'utf-8' codec can't decode byte 0xff in position 1: invalid start byte"
                && decoded([0x61, 0xE4, 0xB8]) == "'utf-8' codec can't decode bytes in position 1-2: unexpected end of data"
                && decoded([0xED, 0xA0, 0x80]) == "'utf-8' codec can't decode byte 0xed in position 0: invalid continuation byte"
                && decoded([0xE4, 0xB8, 0xAD]) == "中")
        check("and read as one character each where Python escapes them",
              decoded([0x7B, 0xE4, 0xB8, 0x31], escaping: true) == "{\u{FFFD}\u{FFFD}1")
        check("a file's line ends are read as Python's text mode reads them",
              Py.universalNewlines("a\r\nb\rc\n") == "a\nb\nc\n")
        let shown = ["it's", "say \"x\"", "both ' \"", "tab\t\u{1}\u{7F}", "\u{A0}\u{200B}é😀"].map(Py.repr)
        check("strings are shown as Python's repr shows them",
              shown == ["\"it's\"", "'say \"x\"'", "'both \\' \"'", "'tab\\t\\x01\\x7f'", "'\\xa0\\u200bé😀'"],
              shown.joined(separator: " "))
        let values = (try? Py.loads("[null, true, 1.0, -0, {\"b\": [\"x\"], \"a\": NaN}]")).map(Py.repr)
        check("and every other value too", values == "[None, True, 1.0, 0, {'b': ['x'], 'a': nan}]", values ?? "")
        let read: [(String, Double?)] = [(" 9999999999 ", 9_999_999_999), ("1_0", 10), ("1__0", nil), ("_1", nil),
                                         ("0x10", nil), ("inf", .infinity), ("１２", 12), ("soon", nil), (".5", 0.5),
                                         ("5.", 5), (".", nil), ("1e1_0", 1e10)]
        let misfloated = read.filter { Py.float($0.0) != $0.1 }
        check("an approval's end in text is read as float() reads it",
              misfloated.isEmpty, misfloated.map(\.0).joined(separator: " | "))
        check("an OS error reads as Python's",
              Py.osError(EACCES, "/a/it's") == "[Errno 13] Permission denied: \"/a/it's\""
                && Py.osError(EISDIR, "/a.tmp", "/a") == "[Errno 21] Is a directory: '/a.tmp' -> '/a'")
        let locked = scratch + "/locked"
        try? FileManager.default.createDirectory(atPath: locked, withIntermediateDirectories: true)
        chmod(locked, 0o555)
        let denied = Py.replace(locked + "/x.json", with: "{}")
        let nested = Py.makedirs(locked + "/a/b")
        chmod(locked, 0o755)
        check("a write that fails says so in Python's words and leaves nothing",
              denied == "[Errno 13] Permission denied: '\(locked)/x.json.tmp'"
                && nested == "[Errno 13] Permission denied: '\(locked)/a'" && !Config.isFile(locked + "/x.json"),
              "\(denied ?? "(written)") / \(nested ?? "(made)")")
        check("folders are made as os.makedirs makes them",
              Py.makedirs(scratch + "/made/a//b/") == nil && Config.isDirectory(scratch + "/made/a/b")
                && Py.makedirs(scratch + "/made/a") == nil)
    }

    // MARK: the policy

    private static func managedPolicy(_ scratch: String) {
        let path = Config.policyPath(), audit = Config.join(Config.stateDir(), "audit.jsonl")
        put(nil, path)
        put(nil, audit)
        let (status, missing) = answer("policy-get")
        let defaults = missing["defaults"] as? [String: Any] ?? [:]
        check("policy-get with no file: nothing stored, the defaults in force",
              status == 0 && missing["exists"] as? Bool == false && (missing["stored"] as? [String: Any])?.isEmpty == true
                && missing["error"] is NSNull && (defaults["approvals"] as? [String: Any])?["timeout"] as? Int == 120
                && (defaults["audit"] as? [String: Any])?["path"] is NSNull, JSON.dumps(missing))

        put("{\"mode\": \"ASK\", \"note\": \"mine\", \"allow\": [1, true, null, \"x\"], \"audit\": {\"keep\": 1},"
            + " \"approvals\": {\"prompt\": \"t\", \"persist\": false, \"extra\": 1}}", path)
        let shaped = answer("policy-get").1["policy"] as? [String: Any] ?? [:]
        let approvals = shaped["approvals"] as? [String: Any] ?? [:]
        check("the policy keeps what else the file holds, as the Python engine's does",
              shaped["mode"] as? String == "ask" && shaped["note"] as? String == "mine"
                && shaped["allow"] as? [String] == ["1", "True", "None", "x"]
                && (shaped["audit"] as? [String: Any])?["keep"] as? Int == 1
                && approvals["prompt"] == nil && approvals["persist"] as? Bool == false && approvals["extra"] as? Int == 1,
              JSON.dumps(shaped))

        let refusals: [(String, String)] = [
            ("{\"mode\": null}", "codex-computer-use: policy.mode must be allowlist|ask|open, got 'none'"),
            ("{\"screenshots_keep\": true}", "codex-computer-use: policy.screenshots_keep must be a whole number "
                + "of screenshots to keep (0 keeps all), got True"),
            ("{\"screenshots_keep\": \"5\"}", "codex-computer-use: policy.screenshots_keep must be a whole number "
                + "of screenshots to keep (0 keeps all), got '5'"),
            ("{\"browser\": []}", "codex-computer-use: policy.browser must be an object with read/write/deny lists"),
            ("{\"browser\": {\"deny\": \"\"}}", "codex-computer-use: policy.browser.deny must be a list of host names"),
            ("{\"browser\": {\"deny\": [\"http://[::1/\"]}}",
             "codex-computer-use: policy.browser.deny must contain host patterns or http(s) URLs, got 'http://[::1/'"),
            ("{\"browser\": {\"read\": [\"localhost:3000\"]}}",
             "codex-computer-use: policy.browser.read must contain host patterns or http(s) URLs, got 'localhost:3000'"),
            ("{\"audit\": 5}", "codex-computer-use: policy.audit must be an object"),
            ("{\"audit\": {\"path\": 7}}", "codex-computer-use: policy.audit.path must be a string"),
            ("{\"audit\": {\"enabled\": \"false\"}}", "codex-computer-use: policy.audit.enabled must be a boolean"),
            ("{\"approvals\": {\"persist\": \"false\"}}", "codex-computer-use: policy.approvals.persist must be a boolean"),
            ("{\"approvals\": {\"timeout\": true}}", "codex-computer-use: policy.approvals.timeout must be a whole number"),
            ("[1]", "policy \(path) does not hold a JSON object"),
            ("{\n  \"mode\": open\n}", "cannot read policy \(path): Expecting value: line 2 column 11 (char 12)"),
        ]
        let worded = refusals.filter { text, expected in
            put(text, path)
            return answer("policy-get").1["error"] as? String != expected
        }
        check("a policy that cannot be used is refused in the Python engine's words",
              worded.isEmpty, worded.map { put($0.0, path); return JSON.dumps(answer("policy-get").1["error"]) }
                .joined(separator: " | "))

        put("{\"mode\": \"open\"}", path)
        let before = Files.read(path)
        let refused = ["{\"mode\": \"open\", \"screenshots\": \"TEXT\"}", "{\"allow\": [1]}", "{\"audit\": 5}", "[]", "",
                       "{", "{\"approvals\": {\"timeout\": \"soon\"}}",
                       "{\"browser\": {\"write\": [\"github.com/x\"]}}",
                       "{\"browser\": {\"deny\": [\"http://[::1/\"]}}",
                       "{\"audit\": {\"path\": 7}}", "{\"audit\": {\"enabled\": \"false\"}}",
                       "{\"approvals\": {\"persist\": 0}}", "{\"browser\": {\"deny\": \"\"}}"]
            .map { answer("policy-set", $0) }
        check("policy-set refuses what is wrong, and the file stays as it was, byte for byte",
              refused.allSatisfy { $0.0 == 1 && $0.1["ok"] as? Bool == false } && Files.read(path) == before
                && refused[0].1["error"] as? String
                    == "codex-computer-use: policy.screenshots must be image|text|both|off, got 'TEXT'"
                && refused[3].1["error"] as? String == "this operation reads a JSON object from stdin"
                && refused[7].1["error"] as? String
                    == "codex-computer-use: policy.browser.write must contain host patterns or http(s) URLs, got 'github.com/x'"
                && records(audit).isEmpty, refused.map { JSON.dumps($0.1["error"]) }.joined(separator: " | "))

        let sent = "{\"note\": \"caf\\u00e9\", \"browser\": {\"read\": [\"https://GitHub.com/x\"]}, \"x\": [1.50, 1e5],"
            + " \"mode\": \"ASK\", \"allow\": [\"Notes\"], \"approvals\": {\"prompt\": \"t\"}}"
        let (written, set) = answer("policy-set", sent)
        let expected = "{\n  \"mode\": \"ASK\",\n  \"allow\": [\n    \"Notes\"\n  ],\n  \"approvals\": {\n"
            + "    \"prompt\": \"t\"\n  },\n  \"browser\": {\n    \"read\": [\n      \"https://GitHub.com/x\"\n    ]\n"
            + "  },\n  \"note\": \"café\",\n  \"x\": [\n    1.5,\n    100000.0\n  ]\n}\n"
        check("policy-set writes the settings in the defaults' order, then the rest, as Python writes them",
              written == 0 && Files.text(path) == expected && !Config.isFile(path + ".tmp"), Files.text(path) ?? "")
        check("and answers with the policy it stands for, normalised",
              ((set["policy"] as? [String: Any])?["browser"] as? [String: Any])?["read"] as? [String] == ["github.com"]
                && (set["policy"] as? [String: Any])?["mode"] as? String == "ask", JSON.dumps(set))
        let logged = records(audit)
        check("and records it with the counts, and nothing of what it holds",
              logged.count == 1 && JSON.dumps(logged[0]) == JSON.dumps([
                  "event": "policy_written", "mode": "ask", "allow": 1, "deny": 0,
                  "browser": ["read": 1, "write": 0, "deny": 0],
              ] as [String: Any]), JSON.dumps(logged))

        // A policy file in a folder this process may not write to.
        let locked = scratch + "/locked-policy"
        try? FileManager.default.createDirectory(atPath: locked, withIntermediateDirectories: true)
        FileManager.default.createFile(atPath: locked + "/policy.json", contents: Data("{}".utf8))
        chmod(locked, 0o555)
        setenv("CUA_MCP_POLICY", locked + "/policy.json", 1)
        let (failed, said) = answer("policy-set", "{\"mode\": \"open\"}")
        setenv("CUA_MCP_POLICY", path, 1)
        chmod(locked, 0o755)
        check("a policy that cannot be written is not, and the reason is Python's OSError",
              failed == 1 && said["error"] as? String == "[Errno 13] Permission denied: '\(locked)/policy.json.tmp'"
                && Files.text(locked + "/policy.json") == "{}", JSON.dumps(said))
        put(nil, path)
        put(nil, audit)
    }

    // MARK: the approvals

    private static func managedApprovals() {
        let path = Config.approvalsPath(), audit = Config.join(Config.stateDir(), "audit.jsonl")
        let later = Int(Date().timeIntervalSince1970) + 600, earlier = later - 1200
        let held = "{\"com.apple.TextEdit\": {\"until\": \(later)}, \"browser:read:github.com\": {\"until\": \(later)},"
            + " \"browser:write:x.example\": {\"until\": \(earlier)}, \"browser:read\": {\"until\": \"\(later)\"},"
            + " \"old\": \"accepted\", \"s\": {\"until\": \"soon\"}, \"é\": {\"until\": \(later).5}}"
        put(held, path)
        let listed = answer("approvals").1["approvals"] as? [[String: Any]] ?? []
        func entry(_ key: String) -> [String: Any] { listed.first { $0["key"] as? String == key } ?? [:] }
        check("approvals lists each by key, the oddly named ones as the Python engine names them",
              listed.map { $0["key"] as? String ?? "" } == ["browser:read", "browser:read:github.com",
                                                            "browser:write:x.example", "com.apple.TextEdit", "s", "é"]
                && entry("browser:read:github.com")["kind"] as? String == "browser"
                && entry("browser:read:github.com")["target"] as? String == "github.com"
                && entry("browser:read")["kind"] as? String == "app" && entry("browser:read")["level"] as? String == "read"
                && entry("com.apple.TextEdit")["level"] is NSNull,
              JSON.dumps(listed))
        check("with whether each is still in force",
              entry("com.apple.TextEdit")["active"] as? Bool == true && entry("browser:write:x.example")["active"] as? Bool == false
                && entry("browser:read")["active"] as? Bool == true && entry("s")["active"] as? Bool == false
                && entry("é")["active"] as? Bool == true)

        put(nil, audit)
        let (_, one) = answer("approval-revoke", "{\"keys\": [\"é\", \"é\", \"absent\", \"old\"]}")
        check("revoking names each removed key once and audits it once, and skips absent or non-dict keys",
              one["removed"] as? [String] == ["é"] && records(audit).count == 1
                && records(audit).allSatisfy { $0["event"] as? String == "approval_revoked" && $0["target"] as? String == "é" },
              JSON.dumps(one))
        check("the file is written again sorted and in ASCII, with only approvals left in it",
              Files.text(path)?.hasPrefix("{\n  \"browser:read\": {\n    \"until\": \"") == true
                && Files.text(path)?.contains("\"old\"") == false && Files.text(path)?.hasSuffix("}") == true
                && Files.text(path)?.contains("é") == false, Files.text(path) ?? "")
        let beforeBad = Files.text(path)
        let badPayloads = ["{}", "{\"keys\": null}", "{\"all\": false}", "{\"all\": 1}", "{\"all\": \"true\"}",
                           "{\"keys\": \"x\"}", "{\"keys\": [1]}", "{\"keys\": [\"s\", null]}", "[]", ""]
        let shapes = badPayloads.map { answer("approval-revoke", $0) }
        check("only all:true revokes everything; empty, null, false and wrong shapes are refused without writing",
              shapes.allSatisfy { $0.0 == 1 && $0.1["ok"] as? Bool == false }
                && shapes.prefix(8).allSatisfy { $0.1["error"] as? String == "pass {\"keys\": [...]} or {\"all\": true}" }
                && Files.text(path) == beforeBad && records(audit).count == 1
                && (answer("approvals").1["approvals"] as? [Any])?.count == 5,
              shapes.map { JSON.dumps($0.1) }.joined(separator: " | "))
        let (emptyStatus, emptyRevoke) = answer("approval-revoke", "{\"keys\": []}")
        let afterEmpty = Files.text(path)
        let (partialStatus, partialRevoke) = answer("approval-revoke", "{\"all\": false, \"keys\": [\"s\"]}")
        check("an empty keys list removes nothing, and all:false with keys revokes only those keys",
              emptyStatus == 0 && (emptyRevoke["removed"] as? [String]) == [] && afterEmpty == beforeBad
                && partialStatus == 0 && (partialRevoke["removed"] as? [String]) == ["s"] && records(audit).count == 2,
              "\(JSON.dumps(emptyRevoke)) / \(JSON.dumps(partialRevoke))")
        let (allStatus, all) = answer("approval-revoke", "{\"all\": true}")
        check("all:true revokes every remaining approval and records each once",
              allStatus == 0 && (all["removed"] as? [String])?.count == 4 && Files.text(path) == "{}"
                && records(audit).count == 6,
              JSON.dumps(all))
        check("and with none left there is nothing to remove",
              (answer("approval-revoke", "{\"all\": true}").1["removed"] as? [String]) == [] && Files.text(path) == "{}")
        put("{\"browser:\u{0301}read:a.example\": {\"until\": \(later)}, \"browser:\u{200D}read:b.example\": {\"until\": \(later)}}", path)
        let combListed = answer("approvals").1["approvals"] as? [[String: Any]] ?? []
        check("browser: approval prefix matches on scalars even before combining marks or ZWJ",
              combListed.count == 2 && combListed.allSatisfy { $0["kind"] as? String == "browser" },
              JSON.dumps(combListed))
        put(nil, path)
        put(nil, audit)
    }

    // MARK: paths and status

    private static func managedPaths(_ scratch: String) {
        let path = Config.policyPath()
        put(nil, path)
        let (_, paths) = answer("paths")
        check("paths names the state files",
              paths["policy"] as? String == path && paths["approvals"] as? String == Config.approvalsPath()
                && paths["audit"] as? String == Config.join(Config.stateDir(), "audit.jsonl")
                && (paths["logs"] as? [String: Any])?["daemon"] as? String == Config.join(Config.stateDir(), "daemon.log")
                && paths["consoleBundleId"] as? String == Config.consoleBundleID, JSON.dumps(paths))
        put("{\"audit\": 5}", path)
        let badAuditPaths = answer("paths")
        check("an invalid audit setting makes policy unreadable, so paths falls back to default audit path",
              badAuditPaths.0 == 0 && badAuditPaths.1["audit"] as? String == Config.join(Config.stateDir(), "audit.jsonl"),
              JSON.dumps(badAuditPaths.1))
        put("{\"mode\": \"nope\"}", path)
        // The report looks for the service's socket under HOME: a HOME of its own keeps it off the real one.
        let home = Config.environment["HOME"], pipe = Config.environment["SKY_CUA_SERVICE_NATIVE_PIPE_PATH"]
        setenv("HOME", scratch + "/home", 1)
        unsetenv("SKY_CUA_SERVICE_NATIVE_PIPE_PATH")
        let (_, status) = answer("status")
        if let home { setenv("HOME", home, 1) } else { unsetenv("HOME") }
        if let pipe { setenv("SKY_CUA_SERVICE_NATIVE_PIPE_PATH", pipe, 1) }
        check("status reports with the defaults and why, and starts nothing",
              status["bridge"] == nil && status["policyMode"] as? String == "allowlist" && status["engine"] as? String == "native"
                && (status["policyError"] as? String)?.hasSuffix("got 'nope'") == true
                && status["socketConnectable"] as? Bool == false, JSON.dumps(status))
        put(nil, path)
        let unknown = Manage.run("nope", input: nil)
        check("every operation has an answer, and anything else is not one",
              Set(Manage.handlers.keys) == Set(Manage.operations) && Manage.readingInput.isSubset(of: Manage.operations)
                && unknown.status == 2 && unknown.answer["error"] as? String == "unknown operation 'nope'",
              JSON.dumps(unknown.answer))
        var options = CommandLineTool.Options()
        let parsed = CommandLineTool.parse(["--manage", "policy-set", "--remove-agent"], into: &options)
        func problem(_ arguments: [String]) -> String {
            var options = CommandLineTool.Options()
            return CommandLineTool.parse(arguments, into: &options) ?? "(accepted)"
        }
        check("--manage takes one of the operations, as argparse would check it",
              parsed == nil && options.manage == "policy-set" && options.flags.contains("--remove-agent")
                && problem(["--manage", "show"]) == "argument --manage: invalid choice: 'show' (choose from 'paths', "
                    + "'status', 'policy-get', 'policy-set', 'approvals', 'approval-revoke', 'vendor', 'vendor-feed')"
                && problem(["--manage"]) == "argument --manage: expected one argument")
    }

    // MARK: removing the LaunchAgent

    private static func removal(_ scratch: String) {
        let home = Config.environment["HOME"]
        setenv("HOME", scratch + "/agent-home", 1)
        defer { if let home { setenv("HOME", home, 1) } else { unsetenv("HOME") } }
        let agents = scratch + "/agent-home/Library/LaunchAgents"
        try? FileManager.default.createDirectory(atPath: agents, withIntermediateDirectories: true)
        let legacy = Guard.agentPlistPath(Guard.legacyAgentLabels[0]), own = Guard.agentPlistPath()
        check("the plists looked at are the scratch HOME's", legacy.hasPrefix(agents) && own.hasPrefix(agents))
        let bare = Guard.removalPlan().map { "\($0.kind.rawValue) \($0.target)" }
        check("with no plist the job is still unloaded, and nothing is deleted",
              bare == ["bootout \(Guard.agentTarget())"], bare.joined(separator: " | "))
        put("<plist/>", legacy)
        put("<plist/>", own)
        let plan = Guard.removalPlan()
        check("an agent of an earlier label goes first, then this one, plist after job",
              plan.map { "\($0.kind.rawValue) \($0.target)" } == [
                  "bootout \(Guard.domain())/\(Guard.legacyAgentLabels[0])", "remove \(legacy)",
                  "bootout \(Guard.agentTarget())", "remove \(own)",
              ], plan.map(\.target).joined(separator: " | "))
        let words = plan.filter { $0.kind == .remove }.map { step in
            [Guard.removalWords(step, failure: nil), Guard.removalWords(step, failure: "[Errno 13] x")]
        }
        check("and each says what the Python engine says: a legacy plist left behind does not stop it",
              words.count == 2
                && words[0][0] == ("retired legacy LaunchAgent \(Guard.legacyAgentLabels[0])", nil)
                && words[0][1] == ("could not remove legacy LaunchAgent \(legacy): [Errno 13] x", nil)
                && words[1][0] == ("removed \(own)", nil)
                && words[1][1] == (nil, "could not remove \(own): [Errno 13] x"))
        check("looking at it deleted nothing", Config.isFile(legacy) && Config.isFile(own))
    }
}
