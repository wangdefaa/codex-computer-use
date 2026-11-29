import Foundation

/// The rest of `cua --selftest`: asking the user, the tools, and the two ways in.
///
/// Nothing here shows a dialog or reaches an app. A script stands in for CUA Console,
/// a closure for the system dialog, a list for the service, and the daemon is this
/// process listening in the scratch state folder.
extension SelfTest {
    private static let textEdit = Target(bundleID: "com.apple.TextEdit", displayName: "TextEdit",
                                         appPath: "/System/Applications/TextEdit.app", risk: nil, warning: nil)

    private static func events(_ path: String) -> [[String: Any]] {
        (Files.text(path) ?? "").split(separator: "\n").compactMap { JSON.object(String($0)) }
    }

    // MARK: the policy file as a document

    static func orderedJSON() {
        let written = "{\"deny\": [], \"mode\":\"ask\", \"note\": \"caf\\u00e9 \\ud83d\\ude00\\n\",\n"
            + " \"nested\": {\"z\": 1, \"a\": [1.50, true, null, {}]}, \"allow\": [\"Notes\"]}"
        let expected = """
            {
              "deny": [],
              "mode": "ask",
              "note": "café 😀\\n",
              "nested": {
                "z": 1,
                "a": [
                  1.50,
                  true,
                  null,
                  {}
                ]
              },
              "allow": [
                "Notes"
              ]
            }
            """
        let shown = OrderedJSON.parse(written)?.dumps()
        check("a document keeps the order of its keys and the way its numbers were written",
              shown == expected, shown ?? "(not read)")
        var held = OrderedJSON.parse("{\"a\": 1, \"b\": 2}") ?? .null
        held.set("a", .string("x"))
        held.set("c", .null)
        check("a key that is set stays where it was, and a new one goes last",
              held.dumps() == "{\n  \"a\": \"x\",\n  \"b\": 2,\n  \"c\": null\n}", held.dumps())
        check("a key written twice keeps its place and takes the later value",
              OrderedJSON.parse("{\"a\": 1, \"b\": 2, \"a\": 3}")?.dumps() == "{\n  \"a\": 3,\n  \"b\": 2\n}")
        let broken = ["{\"a\": }", "{} x", "[1,]", "{\"a\" 1}", "", "{'a': 1}", "01x", "{\"a\": 1"]
        check("what is not JSON is not read", broken.allSatisfy { OrderedJSON.parse($0) == nil },
              broken.filter { OrderedJSON.parse($0) != nil }.joined(separator: " | "))
    }

    static func policyFile() {
        let path = Config.policyPath()
        func put(_ text: String) { try? text.write(toFile: path, atomically: true, encoding: .utf8) }
        func refused(_ text: String, _ entry: String = "Notes", to name: String = "allow", section: String? = nil) -> Bool {
            put(text)
            do { _ = try PolicyFile.add(entry, to: name, section: section); return false } catch {}
            return Files.text(path) == text && !FileManager.default.fileExists(atPath: path + ".tmp")
        }

        put("{\"deny\": [], \"note\": \"mine\", \"mode\": \"ask\", \"allow\": [\"Notes\"],"
            + " \"browser\": {\"deny\": [\"bank.example\"]}}\n")
        let added = try? PolicyFile.add("com.apple.TextEdit", to: "allow")
        let expected = """
            {
              "mode": "ask",
              "allow": [
                "Notes",
                "com.apple.TextEdit"
              ],
              "deny": [],
              "browser": {
                "deny": [
                  "bank.example"
                ]
              },
              "note": "mine"
            }

            """
        check("an entry goes on its list; the settings come in their usual order and the user's own stay",
              Files.text(path) == expected && added?.allow == ["Notes", "com.apple.TextEdit"],
              Files.text(path) ?? "(no file)")
        let again = try? PolicyFile.add("COM.apple.textedit", to: "allow")
        check("what is on a list already is not written again, however it is spelled",
              Files.text(path) == expected && again?.allow == ["Notes", "com.apple.TextEdit"])
        let site = try? PolicyFile.add("github.com", to: "read", section: "browser")
        check("a site goes on its list under browser",
              site?.browserRead == ["github.com"] && site?.browserDeny == ["bank.example"]
                && (Files.text(path) ?? "").contains(
                    "\"browser\": {\n    \"deny\": [\n      \"bank.example\"\n    ],\n    \"read\": [\n"
                        + "      \"github.com\"\n    ]\n  }"), Files.text(path) ?? "(no file)")
        try? FileManager.default.removeItem(atPath: path)
        let first = try? PolicyFile.add("Notes", to: "allow")
        check("with no policy file the entry makes one",
              Files.text(path) == "{\n  \"allow\": [\n    \"Notes\"\n  ]\n}\n" && first?.allow == ["Notes"],
              Files.text(path) ?? "(no file)")
        check("a file that cannot be read as a policy is left exactly as it is",
              refused("{not json") && refused("[1, 2]") && refused("{\"allow\": \"Notes\"}")
                && refused("{\"allow\": [1]}") && refused("{\"mode\": \"anything\"}")
                && refused("{\"screenshots\": \"video\"}") && refused("{\"audit\": 5}")
                && refused("{\"browser\": []}", "github.com", to: "read", section: "browser")
                && refused("{\"browser\": {\"read\": \"all\"}}", "github.com", to: "read", section: "browser"))
        try? FileManager.default.removeItem(atPath: path)
    }

    // MARK: the dialog

    /// A stand-in for CUA Console: it notes what it was asked and whether the lock
    /// was held, then says whatever its `say` file holds.
    private static func console(_ scratch: String, _ name: String, bundleID: String = Config.consoleBundleID,
                                speaks: Int = Dialog.promptProtocol) -> String {
        let bundle = scratch + "/" + name, folder = bundle + "/Contents/MacOS"
        try? FileManager.default.createDirectory(atPath: folder, withIntermediateDirectories: true)
        let info: NSDictionary = ["CFBundleIdentifier": bundleID, "CFBundleExecutable": "console",
                                  "CUAApprovalPrompt": speaks]
        info.write(toFile: bundle + "/Contents/Info.plist", atomically: true)
        let script = """
            #!/bin/sh
            here="$(dirname "$0")"
            cat > "$here/asked.json"
            [ -f \(shellQuoted(ApprovalLock.path)) ] && echo held > "$here/lock"
            say="$(cat "$here/say" 2>/dev/null)"
            case "$say" in
              crash) exit 3 ;;
              hang) exec sleep 20 ;;
              chatter) echo "starting up"; echo '{"answer": "always"}' ;;
              *) echo "$say" ;;
            esac

            """
        try? script.write(toFile: folder + "/console", atomically: true, encoding: .utf8)
        chmod(folder + "/console", 0o755)
        return bundle
    }

    static func dialog(_ scratch: String) {
        defer { DebugDump.noDialog() }
        guard let zh = Dialog.texts["zh"], let en = Dialog.texts["en"] else { return }
        check("the dialog speaks Chinese when the system does, else English",
              Dialog.language(in: "(\n    \"zh-Hans-CN\",\n    \"en-CN\"\n)\n") == "zh"
                && Dialog.language(in: "(\n    \"en-US\",\n    \"zh-Hans-CN\"\n)\n") == "en"
                && Dialog.language(in: "") == "en")
        check("a time is said in whole hours when it is one",
              Dialog.duration(30, en) == "30 minutes" && Dialog.duration(1, en) == "1 minute"
                && Dialog.duration(60, en) == "1 hour" && Dialog.duration(120, en) == "2 hours"
                && Dialog.duration(90, en) == "90 minutes" && Dialog.duration(60, zh) == "1 小时"
                && Dialog.buttons(30, zh) == ["拒绝", "允许 30 分钟", "始终允许"]
                && Dialog.buttons(120, en) == ["Deny", "Allow for 2 hours", "Always allow"])
        let subject: [String: Any] = ["kind": "app", "name": "TextEdit", "id": "com.apple.TextEdit",
                                      "path": NSNull(), "warning": "Careful.", "risk": "low"]
        let lines = Dialog.message(subject, minutes: 30, en).components(separatedBy: "\n")
        check("the question names the app, its warning and its risk, then what the buttons do",
              lines.count == 5 && lines[1] == "Careful." && lines[2] == "Risk level: low" && lines[3].isEmpty
                && lines[0] == "An AI agent wants to control \"TextEdit\" (com.apple.TextEdit) through Computer Use."
                && lines[4].hasPrefix("\"Allow for 30 minutes\" stops the asking"), lines.joined(separator: " / "))
        let site = Dialog.message(["kind": "write", "host": "github.com"], minutes: 60, zh).components(separatedBy: "\n")
        check("a site is asked about by its host",
              site.count == 3 && site[0] == "AI 想在网站 github.com 上点击、跳转或占用标签页（也包括读取页面）。"
                && site[2].hasPrefix("「允许 1 小时」期间不再询问这一项"), site.joined(separator: " / "))
        let labels = Dialog.buttons(30, en)
        check("of the system dialog's buttons only the two that allow do; anything else is a no",
              Dialog.answer(0, "Allow for 30 minutes\n", "", labels) == .temporary
                && Dialog.answer(0, "Always allow\n", "", labels) == .always
                && Dialog.answer(0, "Deny\n", "", labels) == .deny && Dialog.answer(0, "OK\n", "", labels) == .deny
                && Dialog.answer(0, "", "", labels) == .deny && Dialog.answer(0, "gave-up\n", "", labels) == .timeout
                && Dialog.answer(1, "", "execution error: User canceled. (-128)", labels) == .deny
                && Dialog.answer(1, "Always allow\n", "no window server", labels) == .unavailable)

        let bundle = console(scratch, "Fake Console.app"), folder = bundle + "/Contents/MacOS"
        let old = console(scratch, "Old Console.app", speaks: 0)
        let other = console(scratch, "Other.app", bundleID: "com.example.other")
        let binary = folder + "/console"
        Dialog.consoleBundles = { [scratch + "/Missing.app", old, other, bundle] }
        check("the console that can ask is known by what its Info.plist says",
              Dialog.consoleHelper() == binary, Dialog.consoleHelper() ?? "(none)")
        Dialog.consoleBundles = { [scratch + "/Missing.app", old, other] }
        check("an older build, or another app under that name, is not asked", Dialog.consoleHelper() == nil)

        func told(_ line: String, timeout: Int = 30) -> Dialog.Answer? {
            try? line.write(toFile: folder + "/say", atomically: true, encoding: .utf8)
            return Dialog.consoleAnswer(binary, subject, timeout: timeout, minutes: 45)
        }
        let four = ["deny", "temporary", "always", "timeout"].map { told("{\"answer\": \"\($0)\"}")?.rawValue ?? "(none)" }
        check("the console's four answers are taken as they are",
              four == ["deny", "temporary", "always", "timeout"], four.joined(separator: " "))
        let asked = JSON.object(Files.text(folder + "/asked.json") ?? "") ?? [:]
        check("it is told what is asked, for how long, and in which language",
              asked["kind"] as? String == "app" && asked["id"] as? String == "com.apple.TextEdit"
                && asked["timeout"] as? Int == 30 && asked["minutes"] as? Int == 45
                && ["zh", "en"].contains((asked["language"] as? String) ?? ""), JSON.dumps(asked))
        let stray = ["{\"answer\": \"unavailable\"}", "{\"answer\": \"yes\"}", "{\"answer\": true}", "allow", "always",
                     "", "[\"always\"]", "crash"].filter { told($0) != nil }
        check("anything else it says is not an answer, and neither is a crash", stray.isEmpty,
              stray.joined(separator: " | "))
        check("the last line counts when it says more than one", told("chatter") == .always)
        check("a console that is not there, or cannot be started, has not asked",
              Dialog.consoleAnswer(nil, subject) == nil && Dialog.consoleAnswer(scratch + "/nothing", subject) == nil)
        let grace = Dialog.promptGrace, began = Date()
        Dialog.promptGrace = 0.5
        let hung = told("hang", timeout: 0)
        Dialog.promptGrace = grace
        check("one that stays past its time counts as nobody answering",
              hung == .timeout && Date().timeIntervalSince(began) < 5)

        var shown: [String] = [], holder: Int?
        Dialog.systemDialog = { text, _, _ in
            shown.append(text)
            holder = JSON.object(Files.text(ApprovalLock.path) ?? "")?["pid"] as? Int
            return .deny
        }
        Dialog.consoleBundles = { [bundle] }
        try? FileManager.default.removeItem(atPath: folder + "/lock")
        try? "{\"answer\": \"temporary\"}".write(toFile: folder + "/say", atomically: true, encoding: .utf8)
        let answer = Dialog.ask(subject, timeout: 30, minutes: 30)
        check("the lock is held while the console asks and gone once it has answered",
              answer == .temporary && Files.text(folder + "/lock") == "held\n" && shown.isEmpty
                && !FileManager.default.fileExists(atPath: ApprovalLock.path))
        try? "crash".write(toFile: folder + "/say", atomically: true, encoding: .utf8)
        let fallen = Dialog.ask(subject, timeout: 30, minutes: 30)
        check("when the console cannot ask, the system dialog does, under the same lock",
              fallen == .deny && shown == [Dialog.message(subject, minutes: 30)] && holder == Int(getpid())
                && !FileManager.default.fileExists(atPath: ApprovalLock.path))
    }

    // MARK: asking

    static func asking(_ scratch: String) {
        defer {
            DebugDump.noDialog()
            try? FileManager.default.removeItem(atPath: Config.approvalsPath())
            try? FileManager.default.removeItem(atPath: Config.policyPath())
        }
        let log = scratch + "/asking.jsonl", key = textEdit.bundleID
        var asks = 0, next = Dialog.Answer.deny
        Dialog.consoleBundles = { [] }
        Dialog.systemDialog = { _, _, _ in asks += 1; return next }
        func policy(_ extra: [String: Any] = [:]) -> Policy {
            let stored: [String: Any] = ["mode": "ask", "audit": ["path": log]]
            return (try? Policy.from(stored.merging(extra) { _, given in given })) ?? Policy()
        }
        func grant(_ held: inout Policy, _ target: Target = textEdit) -> String? {
            try? Authorization.authorize(&held, target, target.displayName, hosts: [])
        }
        func refusal(_ answer: Dialog.Answer) -> String {
            next = answer
            var held = policy()
            return denial { try Authorization.authorize(&held, textEdit, "TextEdit", hosts: []) } ?? "(granted)"
        }

        let wait = policy().approvalsTimeout
        let said = [refusal(.deny), refusal(.timeout), refusal(.unavailable)]
        check("a no, a silence and no dialog at all each refuse in their own words",
              said[0] == "The user did not approve Computer Use to use TextEdit."
                && said[1] == "Nobody answered the approval dialog within \(wait)s, so Computer Use may not use TextEdit."
                && said[2] == "Computer Use could not show an approval dialog here, so it may not use TextEdit. "
                    + "Add it to the allow lists in \(Config.policyPath()) instead.", said.joined(separator: " | "))

        asks = 0
        var listed = policy(["deny": ["TextEdit"]]), console = policy()
        let managed = Target(bundleID: Config.consoleBundleID, displayName: "CUA Console", appPath: nil, risk: nil,
                             warning: nil)
        check("what is denied outright is not asked about: the deny list, and the console app",
              grant(&listed) == nil && grant(&console, managed) == nil && asks == 0)

        next = .temporary
        var held = policy()
        let granted = grant(&held)
        let until = (Approvals.load()[key]?["until"] as? Int) ?? 0
        let expected = Int(Date().timeIntervalSince1970) + held.temporaryMinutes * 60
        check("\"allow for a while\" grants, and is kept in approvals.json until it runs out",
              granted == textEdit.appPath && asks == 1 && abs(until - expected) <= 5
                && !FileManager.default.fileExists(atPath: Config.policyPath()), "\(until) against \(expected)")
        var later = policy()
        check("so the next process does not ask again", grant(&later) != nil && asks == 1)
        try? FileManager.default.removeItem(atPath: Config.approvalsPath())
        check("nor does this one, whatever becomes of the file", grant(&held) != nil && asks == 1)
        var quiet = policy(["approvals": ["persist": false]])
        check("with persist off the answer stays in the process that asked",
              grant(&quiet) != nil && grant(&quiet) != nil && asks == 2
                && !FileManager.default.fileExists(atPath: Config.approvalsPath()))

        next = .always
        asks = 0
        let stored = "{\"note\": \"mine\", \"mode\": \"ask\", \"audit\": {\"path\": \(JSON.literal(log))}}\n"
        try? stored.write(toFile: Config.policyPath(), atomically: true, encoding: .utf8)
        try? FileManager.default.removeItem(atPath: log)
        var keen = (try? Policy.load()) ?? Policy()
        let always = grant(&keen)
        let file = JSON.object(Files.text(Config.policyPath()) ?? "") ?? [:]
        check("\"always allow\" puts the app on the allow list, in the file and in this process",
              always != nil && file["allow"] as? [String] == [key] && keen.allow == [key]
                && file["note"] as? String == "mine" && grant(&keen) != nil && asks == 1,
              Files.text(Config.policyPath()) ?? "(no file)")
        check("nothing is added to the remembered approvals for it",
              Approvals.load()[key] == nil && keen.sessionApprovals.isEmpty,
              JSON.dumps(Approvals.load()))
        let noted = events(log).map { event -> String in
            var event = event
            event["ts"] = nil
            return JSON.dumps(event)
        }
        check("and the audit log says what was answered and where it went",
              noted == ["{\"answer\": \"always\", \"event\": \"approval\", \"target\": \"\(key)\"}",
                        "{\"event\": \"allow_listed\", \"list\": \"allow\", \"target\": \"\(key)\"}"],
              noted.joined(separator: " "))

        // A policy file that cannot be written: its folder is a file.
        FileManager.default.createFile(atPath: scratch + "/afile", contents: Data())
        setenv("CUA_MCP_POLICY", scratch + "/afile/policy.json", 1)
        asks = 0
        var stuck = policy()
        let once = grant(&stuck), twice = grant(&stuck)
        setenv("CUA_MCP_POLICY", scratch + "/state/policy.json", 1)
        try? FileManager.default.removeItem(atPath: Config.policyPath())
        var unkept = policy(["approvals": ["persist": false]])
        check("an \"always\" that cannot go on the list lasts as long as the process that asked",
              once != nil && twice != nil && asks == 1 && stuck.allow.isEmpty
                && stuck.sessionApprovals[key] as? String == "accepted"
                && grant(&unkept) != nil && grant(&unkept) != nil && asks == 2
                && unkept.allow.isEmpty && unkept.sessionApprovals[key] as? String == "accepted"
                && !FileManager.default.fileExists(atPath: Config.policyPath()))
        let places = ["com.apple.TextEdit", "browser:read:github.com", "browser:write:a.b:8080", "browser:other:x",
                      "browser:read:"].map { key -> String in
            guard let place = Authorization.list(for: key) else { return "none" }
            return "\(place.section ?? "-") \(place.name) \(place.entry)"
        }
        check("an approval names the list it would go on",
              places == ["- allow com.apple.TextEdit", "browser read github.com", "browser write a.b:8080", "none", "none"],
              places.joined(separator: " | "))
    }

    // MARK: the tools

    static func tools(_ scratch: String) throws {
        defer {
            DebugDump.noDialog()
            Typing.keyboardGiven = nil
            try? FileManager.default.removeItem(atPath: Config.approvalsPath())
            try? FileManager.default.removeItem(atPath: Config.policyPath())
        }
        let log = scratch + "/tools.jsonl", policyPath = Config.policyPath()
        let perform = Service.Request.performAction, look = Service.Request.getSkyshot
        let resolved: [String: Any] = ["bundleIdentifier": "com.apple.TextEdit", "displayName": "TextEdit",
                                       "appPath": "/System/Applications/TextEdit.app"]
        let fine: [String: Any] = ["ok": true, "result": NSNull()]
        func state(_ value: String, hosts: [String] = [], screenshot: String? = nil) -> [String: Any] {
            let text = "0 window\n\t1 text area Value: \(value)\n\nThe focused UI element is 1 text area Value: \(value)"
            var skyshot: [String: Any] = ["text": text, "observedHostnames": hosts]
            if let screenshot { skyshot["screenshot"] = ["url": screenshot] }
            return ["ok": true, "result": ["skyshot": skyshot]]
        }
        func decision(_ word: String) -> [String: Any] {
            ["ok": true, "result": ["decision": word, "target": resolved] as [String: Any]]
        }
        var sent: [(type: String, payload: [String: Any])] = []
        var replies: [String: [[String: Any]]] = [:]
        func write(_ policy: [String: Any]) throws {
            let stored: [String: Any] = ["mode": "open", "screenshots": "text", "audit": ["path": log]]
            try JSON.dumps(stored.merging(policy) { _, given in given })
                .write(toFile: policyPath, atomically: true, encoding: .utf8)
        }
        /// A service on that policy, with a list where the real one would be.
        func service(_ policy: [String: Any] = [:]) throws -> Service {
            try write(policy)
            try? FileManager.default.removeItem(atPath: log)
            sent = []
            replies = [Authorization.policyRequest: [decision("allowed")], look: [state("hello")], perform: [fine]]
            let made = try Service()
            made.transport = { type, payload, _ in
                sent.append((type, payload))
                var queued = replies[type] ?? []
                // The last reply of a kind is given again for as long as it is asked for.
                let reply = queued.count > 1 ? queued.removeFirst() : queued.first
                replies[type] = queued
                return reply ?? fine
            }
            return made
        }
        func actions() -> [String] {
            sent.filter { $0.type == perform }.map { JSON.dumps($0.payload["action"]) }
        }
        func words(_ result: [String: Any], _ block: Int = 0) -> String {
            let blocks = result["content"] as? [[String: Any]] ?? []
            return block < blocks.count ? (blocks[block]["text"] as? String) ?? "" : ""
        }
        func said(_ result: [String: Any]) -> [String: Any] { JSON.object(words(result)) ?? [:] }
        func failed(_ result: [String: Any]) -> Bool { JSON.truthy(result["isError"]) }
        let app = "TextEdit"

        var tools = try service()
        let clicked = tools.handleToolCall("click", ["app": app, "element_index": 5])
        check("a click names the element by the number it was read under, in the app the service resolved",
              sent.map(\.type) == [Authorization.policyRequest, perform]
                && JSON.dumps(sent.last?.payload) == "{\"action\": {\"click\": {\"at\": {\"elementID\": {\"_0\": \"5\"}}, "
                    + "\"clickCount\": 1, \"mouseButton\": 0}}, \"app\": \"/System/Applications/TextEdit.app\"}"
                && JSON.dumps(said(clicked)) == "{\"app\": \"com.apple.TextEdit\", \"ok\": true, \"tool\": \"click\"}",
              JSON.dumps(sent.last?.payload) + " " + words(clicked))
        // The service can go away under a session that stays: the bridge is built again, once.
        let unreachable: [String: Any] = ["ok": false, "kind": "transport", "error": "cua connect failed: connect ECONNREFUSED"]
        tools = try service()
        replies[Authorization.policyRequest] = [unreachable, decision("allowed")]
        let again = tools.handleToolCall("click", ["app": app, "element_index": 5])
        check("an app asked about over a lost bridge is asked about again, and the call goes on",
              !failed(again) && sent.map(\.type) == [Authorization.policyRequest, Authorization.policyRequest, perform],
              sent.map(\.type).joined(separator: " ") + " " + words(again))
        tools = try service()
        replies[Authorization.policyRequest] = [unreachable]
        let away = tools.handleToolCall("click", ["app": app, "element_index": 5])
        check("and twice is all: a service that stays away is the refusal it was",
              failed(away) && sent.map(\.type) == [Authorization.policyRequest, Authorization.policyRequest]
                && words(away) == "Computer Use service could not resolve app 'TextEdit': "
                    + "cua connect failed: connect ECONNREFUSED",
              sent.map(\.type).joined(separator: " ") + " " + words(away))
        tools = try service()
        _ = tools.handleToolCall("click", ["app": app, "x": 10, "y": 20.5, "mouse_button": "Right", "click_count": 2])
        _ = tools.handleToolCall("scroll", ["app": app, "element_index": "3", "direction": "D", "pages": 2])
        _ = tools.handleToolCall("drag", ["app": app, "from_x": 1, "from_y": 2, "to_x": 3.5, "to_y": 4])
        _ = tools.handleToolCall("select_text", ["app": app, "element_index": 1, "text": "ell", "prefix": "h"])
        _ = tools.handleToolCall("perform_secondary_action", ["app": app, "element_index": 0, "action": "Raise"])
        check("each action is sent in the shape the service takes it in",
              actions() == [
                "{\"click\": {\"at\": {\"coordinate\": {\"_0\": [10.0, 20.5]}}, \"clickCount\": 2, \"mouseButton\": 1}}",
                "{\"scroll\": {\"at\": {\"elementID\": {\"_0\": \"3\"}}, \"direction\": \"down\", \"pages\": 2.0}}",
                "{\"drag\": {\"from\": [1.0, 2.0], \"to\": [3.5, 4.0]}}",
                "{\"selectText\": {\"elementID\": \"1\", \"prefix\": \"h\", \"selection\": \"text\", \"text\": \"ell\"}}",
                "{\"performSecondaryAction\": {\"action\": \"Raise\", \"elementID\": \"0\"}}",
              ], actions().joined(separator: "\n     "))

        tools = try service()
        let malformed: [(String, [String: Any])] = [
            ("click", ["app": app]), ("click", ["element_index": 1]), ("click", ["app": app, "x": true, "y": 2]),
            ("click", ["app": app, "x": 1, "y": 2, "mouse_button": "side"]),
            ("scroll", ["app": app, "element_index": 1, "direction": "sideways"]),
            ("scroll", ["app": app, "element_index": 1, "direction": "up", "pages": 0]),
            ("drag", ["app": app, "from_x": 1, "from_y": 2, "to_x": 3]), ("press_key", ["app": app, "key": " "]),
            ("paste", ["app": app, "text": "x", "format": "rtf"]), ("paste", ["app": app]),
            ("type_text", ["app": app, "text": "x", "method": "typewriter"]), ("type_text", ["app": app]),
            ("set_value", ["app": app, "value": "x"]), ("select_text", ["app": app, "element_index": 1, "selection": "all"]),
            ("perform_secondary_action", ["app": app, "element_index": 1]), ("nope", [:]),
        ]
        let passed = malformed.filter { !failed(tools.handleToolCall($0.0, $0.1)) }.map(\.0)
        check("a call that is not well formed is refused before anything is done",
              passed.isEmpty && actions().isEmpty, passed.joined(separator: " "))
        check("and so is one whose arguments are not an object",
              words(tools.handle(["name": "click", "arguments": [1]])) == "arguments must be an object")

        Typing.keyboardGiven = true
        tools = try service()
        let typed = tools.handleToolCall("type_text", ["app": app, "text": "a, b!"])
        check("on a plain keyboard, text the keys can produce is typed",
              actions() == ["{\"type\": {\"_0\": \"a, b!\"}}"] && said(typed)["method"] as? String == "keys")
        Typing.keyboardGiven = false
        tools = try service()
        let pasted = tools.handleToolCall("type_text", ["app": app, "text": "a, b!"])
        check("under an input method the same text is pasted",
              actions() == ["{\"paste\": {\"format\": \"text\", \"text\": \"a, b!\"}}"]
                && said(pasted)["method"] as? String == "paste", actions().joined(separator: " "))
        tools = try service()
        _ = tools.handleToolCall("type_text", ["app": app, "text": "你好\r\n\n世界"])
        check("a paste goes line by line, and each line break is a press of Return",
              actions() == ["{\"paste\": {\"format\": \"text\", \"text\": \"你好\"}}", "{\"pressKey\": {\"_0\": \"Return\"}}",
                            "{\"pressKey\": {\"_0\": \"Return\"}}", "{\"paste\": {\"format\": \"text\", \"text\": \"世界\"}}"],
              actions().joined(separator: " "))

        let unread: [String: Any] = ["ok": false, "kind": "service", "error": "TextEdit did not read the clipboard"]
        tools = try service()
        replies[perform] = [unread, fine]
        let fell = tools.handleToolCall("type_text", ["app": app, "text": "a, b!"])
        check("a paste the app did not pick up is typed instead, and the answer says so",
              actions().count == 2 && actions().last == "{\"type\": {\"_0\": \"a, b!\"}}"
                && JSON.dumps(said(fell)) == "{\"app\": \"com.apple.TextEdit\", \"fallback_from\": \"paste\", "
                    + "\"method\": \"keys\", \"ok\": true, \"tool\": \"type_text\"}", words(fell))
        tools = try service()
        replies[perform] = [unread]
        let lost = tools.handleToolCall("type_text", ["app": app, "text": "né"])
        let asked = tools.handleToolCall("type_text", ["app": app, "text": "a, b!", "method": "paste"])
        check("unless the keys would drop some of it, or a paste was what was asked for",
              failed(lost) && failed(asked) && actions().count == 2, words(lost) + " | " + words(asked))

        tools = try service()
        replies[perform] = [["ok": false, "kind": "service", "error": "noActiveSession (-10011)"], fine]
        let opened = tools.handleToolCall("press_key", ["app": app, "key": "Return"])
        check("an action the service wants a session for gets one, and is sent again",
              !failed(opened) && sent.map(\.type) == [Authorization.policyRequest, perform, look, perform])
        tools = try service()
        replies[perform] = [["ok": false, "kind": "service", "error": "element 5 is gone"]]
        let gone = tools.handleToolCall("click", ["app": app, "element_index": 5, "observe": true])
        check("any other refusal by the service stands, and nothing is read after it",
              failed(gone) && words(gone) == "element 5 is gone" && sent.count == 2)

        tools = try service()
        let quiet = tools.handleToolCall("set_value", ["app": app, "element_index": 1, "value": "hello"])
        let unseen = sent.count
        let seen = tools.handleToolCall("set_value", ["app": app, "element_index": 1, "value": "hello", "observe": true])
        let wrong = tools.handleToolCall("set_value", ["app": app, "element_index": 1, "value": "other", "observe": true])
        let unlisted = tools.handleToolCall("set_value", ["app": app, "element_index": 2, "value": "hello", "observe": true])
        check("the state is read after an action only when it is asked for",
              unseen == 2 && said(quiet)["verified"] == nil && (quiet["content"] as? [Any])?.count == 1
                && (seen["content"] as? [Any])?.count == 2 && words(seen, 1).hasPrefix("0 window\n\t1 text area"))
        check("and then says whether the element shows what was put there",
              said(seen)["verified"] as? Bool == true && said(wrong)["verified"] as? Bool == false
                && said(unlisted)["verified"] == nil && said(unlisted)["ok"] as? Bool == true, words(unlisted))
        replies[look] = [["ok": false, "kind": "service", "error": "boom"]]
        let blind = tools.handleToolCall("press_key", ["app": app, "key": "a", "observe": true])
        check("a state that cannot be read does not turn a finished action into a failure",
              !failed(blind) && said(blind)["ok"] as? Bool == true && words(blind, 1) == "[state unavailable: boom]")

        let secret = "selftest-typed-\(getpid())"
        tools = try service()
        _ = tools.handleToolCall("type_text", ["app": app, "text": secret, "method": "keys"])
        _ = tools.handleToolCall("paste", ["app": app, "text": secret])
        _ = tools.handleToolCall("set_value", ["app": app, "element_index": 1, "value": secret])
        _ = tools.handleToolCall("select_text", ["app": app, "element_index": 1, "text": secret])
        _ = tools.handleToolCall("press_key", ["app": app, "key": "super+c"])
        let record = events(log).filter { $0["event"] as? String == "action" }
        check("the audit log has every action and none of the text",
              record.compactMap { $0["tool"] as? String } == ["type_text", "paste", "set_value", "select_text", "press_key"]
                && !(Files.text(log) ?? secret).contains(secret)
                && record.prefix(4).allSatisfy { ($0["arguments"] as? [String: Any])?["redacted"] as? Bool == true }
                && JSON.dumps(record.last?["arguments"]) == "{\"pressKey\": {\"_0\": \"super+c\"}}",
              Files.text(log) ?? "(no log)")

        tools = try service(["browser": ["deny": ["bank.example"]]])
        replies[look] = [state("x", hosts: ["www.bank.example"]), state("x", hosts: ["ok.example"])]
        let hidden = tools.handleToolCall("get_app_state", ["app": app])
        let barred = tools.handleToolCall("click", ["app": app, "element_index": 1])
        let shown = tools.handleToolCall("get_app_state", ["app": app])
        let free = tools.handleToolCall("click", ["app": app, "element_index": 1])
        check("an app last seen on a denied site is neither read nor acted on until it shows another page",
              failed(hidden) && failed(barred) && words(barred).contains("was last seen showing www.bank.example")
                && !failed(shown) && !failed(free) && actions().count == 1, words(barred))

        tools = try service()
        replies[Authorization.policyRequest] = [decision("forbidden"), decision("DENIED"),
                                                ["ok": false, "error": "Ambiguous app identifier"]]
        let service3 = (1...3).map { _ in words(tools.handleToolCall("get_app_state", ["app": app])) }
        check("what the service forbids, blocks or cannot find goes no further",
              service3 == ["Computer Use is not allowed to use 'com.apple.TextEdit' for safety reasons.",
                           "Computer Use is blocked from using 'com.apple.TextEdit' by your organization's policy.",
                           "Computer Use service could not resolve app 'TextEdit': Ambiguous app identifier"]
                && sent.count == 3, service3.joined(separator: " | "))

        tools = try service(["mode": "allowlist"])
        let outside = tools.handleToolCall("click", ["app": app, "element_index": 1])
        let refusal = events(log).last ?? [:]
        check("a refusal is written to the audit log with the tool and the app that were asked for",
              failed(outside) && actions().isEmpty && refusal["event"] as? String == "refused"
                && refusal["tool"] as? String == "click" && refusal["app"] as? String == app, JSON.dumps(refusal))
        try write(["mode": "allowlist", "allow": ["TextEdit"]])
        let inside = tools.handleToolCall("click", ["app": app, "element_index": 1])
        try "{broken".write(toFile: policyPath, atomically: true, encoding: .utf8)
        let stopped = tools.handleToolCall("click", ["app": app, "element_index": 1])
        try write(["mode": "allowlist", "allow": ["com.apple.TextEdit"]])
        let mended = tools.handleToolCall("click", ["app": app, "element_index": 1])
        check("a session follows the policy file: an edit takes hold, a broken file stops everything until mended",
              !failed(inside) && failed(stopped) && words(stopped).hasSuffix("Nothing runs until the policy file is fixed.")
                && !failed(mended) && actions().count == 2, words(stopped))

        var asks = 0
        Dialog.systemDialog = { _, _, _ in asks += 1; return .temporary }
        tools = try service(["mode": "ask"])
        _ = tools.handleToolCall("press_key", ["app": app, "key": "a"])
        _ = tools.handleToolCall("press_key", ["app": app, "key": "b"])
        let before = asks
        try? FileManager.default.removeItem(atPath: Config.approvalsPath())
        _ = tools.handleToolCall("press_key", ["app": app, "key": "c"])
        DebugDump.noDialog()
        check("an approval withdrawn from approvals.json is withdrawn from a running session",
              before == 1 && asks == 2 && actions().count == 3, "\(before) then \(asks)")

        tools = try service()
        replies[Service.Request.frontmostWindow] = [["ok": true, "result": [
            "bundleIdentifier": "com.apple.TextEdit", "name": "TextEdit", "windowTitle": "doc.txt", "pid": 1,
        ] as [String: Any]]]
        replies[Service.Request.listApps] = [["ok": true, "result": [
            ["bundleIdentifier": "a.b", "displayName": "A", "isRunning": true, "secret": 1] as [String: Any],
            ["displayName": "Nameless"], [String: Any](),
        ]]]
        let front = said(tools.handleToolCall("frontmost_window", [:]))
        let apps = JSON.parse(words(tools.handleToolCall("list_apps", [:]))) as? [[String: Any]] ?? []
        check("the front window and the list of apps are passed on field by field, nothing else",
              JSON.dumps(front) == "{\"bundleIdentifier\": \"com.apple.TextEdit\", \"name\": \"TextEdit\", "
                    + "\"windowTitle\": \"doc.txt\"}"
                && apps.map { JSON.dumps($0["id"]) } == ["\"a.b\"", "\"Nameless\"", "\"unknown\""]
                && apps.allSatisfy { $0.count == 7 && $0["secret"] == nil }, JSON.dumps(apps))

        let shot = scratch + "/tools-shot.png"
        FileManager.default.createFile(atPath: shot, contents: Data([0xFF, 0xD8, 0xFF, 0xE0, 9, 9]))
        tools = try service(["screenshots": "image", "screenshots_keep": 2])
        replies[look] = [state("hello", screenshot: URL(fileURLWithPath: shot).absoluteString)]
        let payload = CommandLineTool.toolPayload(tools, "get_app_state", ["app": app])
        let image = (payload["content"] as? [[String: Any]])?.last ?? [:]
        check("on the command line a screenshot is a file under the state folder, not bytes in the answer",
              payload["tool"] as? String == "get_app_state" && payload["isError"] as? Bool == false
                && image["data"] == nil && ((image["path"] as? String) ?? "").hasPrefix(Config.stateDir() + "/screenshots/"),
              JSON.dumps(image))

        // Service error hints through handleToolCall.
        tools = try service()
        replies[perform] = [["ok": false, "kind": "service", "error": "-10005 cannotClickOffscreenElement"]]
        let hinted = tools.handleToolCall("click", ["app": app, "element_index": 5])
        let hintedAudit = events(log).last ?? [:]
        let expectedHinted = "-10005 cannotClickOffscreenElement\n"
            + "Hint: That element is outside the visible part of the window. Click it by its x and y in the screenshot instead of by element_index.\n"
            + "Next: get_app_state {\"app\": \"TextEdit\"}"
        check("a matching runtime error from the service ends with Hint: and Next:, while the audit reason stays bare",
              failed(hinted) && words(hinted) == expectedHinted
                && hintedAudit["reason"] as? String == "-10005 cannotClickOffscreenElement"
                && !((hintedAudit["reason"] as? String) ?? "").contains("Hint:"),
              words(hinted) + " | audit=" + JSON.dumps(hintedAudit))

        tools = try service(["deny": ["cannotClickOffscreenElement"]])
        replies[Authorization.policyRequest] = [["ok": true, "result": [
            "decision": "allowed",
            "target": ["bundleIdentifier": "com.example.off", "displayName": "cannotClickOffscreenElement",
                       "appPath": "/Applications/Off.app"] as [String: Any],
        ] as [String: Any]]]
        let deniedWithNeedle = tools.handleToolCall("click", ["app": "cannotClickOffscreenElement", "element_index": 1])
        check("a denied error whose text contains a hint needle gets no hint",
              failed(deniedWithNeedle) && words(deniedWithNeedle).contains("cannotClickOffscreenElement")
                && !words(deniedWithNeedle).contains("Hint:") && !words(deniedWithNeedle).contains("Next:"),
              words(deniedWithNeedle))

        tools = try service()
        tools.browser = ListedBrowser(["tabs": [["error": "-10005 cannotClickOffscreenElement"],
                                                ["fails": "node_repl exited before answering"]]])
        let browserErr = tools.handleToolCall("browser_tabs", [:])
        let browserRuntime = tools.handleToolCall("browser_tabs", [:])
        check("browser tools never get service hints",
              failed(browserErr) && words(browserErr) == "-10005 cannotClickOffscreenElement"
                && failed(browserRuntime) && words(browserRuntime) == "node_repl exited before answering",
              words(browserErr) + " | " + words(browserRuntime))

        // An app the service cannot find is a failure with a way out; a service that is
        // not there, and an identifier two apps share, are told as they are (above).
        tools = try service()
        replies[Authorization.policyRequest] = [["ok": false, "error": "Invalid app: Nope"]]
        let unknownApp = tools.handleToolCall("get_app_state", ["app": "Nope"])
        let unknownAudit = events(log).last ?? [:]
        check("an app the service cannot find: the way to the names it does know, and nothing is read",
              failed(unknownApp)
                && words(unknownApp) == "Computer Use service could not resolve app 'Nope': Invalid app: Nope\n"
                    + "Hint: No app matched that name. Use a bundle identifier from list_apps.\nNext: list_apps {}"
                && sent.map(\.type) == [Authorization.policyRequest]
                && unknownAudit["event"] as? String == "refused"
                && unknownAudit["reason"] as? String
                    == "Computer Use service could not resolve app 'Nope': Invalid app: Nope",
              words(unknownApp) + " | audit=" + JSON.dumps(unknownAudit))

        // get_app_state narrowing: disableDiff, instructions order, screenshot block, early validation.
        let narrowShot = URL(fileURLWithPath: shot).absoluteString
        let richSkyshot: [String: Any] = ["ok": true, "result": ["skyshot": [
            "text": "Window: \"Doc\", App: TextEdit.\n0 window Doc\n\t1 group Panel\n\t\t2 button Save\n\t\t3 button Cancel\n\nThe focused UI element is 2 button Save",
            "appSpecificInstructions": "Be careful.",
            "screenshot": ["url": narrowShot],
            "observedHostnames": [String](),
        ] as [String: Any]]]
        tools = try service(["screenshots": "image"])
        replies[look] = [richSkyshot]
        let queried = tools.handleToolCall("get_app_state", ["app": app, "query": "save", "disable_diff": false])
        let queriedPayload = sent.last { $0.type == look }?.payload ?? [:]
        let queriedBlocks = queried["content"] as? [[String: Any]] ?? []
        let expectedQueriedText = "<app_specific_instructions>\nBe careful.\n</app_specific_instructions>\n"
            + "Window: \"Doc\", App: TextEdit.\n0 window Doc\n\t1 group Panel\n\t\t2 button Save\n"
            + "[query \"save\": 1 of 4 elements match; shown with the elements they are inside]\n"
            + "\nThe focused UI element is 2 button Save"
        check("get_app_state with query forces disableDiff true, keeps app instructions first and keeps the screenshot",
              !failed(queried) && queriedPayload["disableDiff"] as? Bool == true
                && words(queried) == expectedQueriedText
                && queriedBlocks.count == 2 && queriedBlocks[1]["type"] as? String == "image",
              JSON.dumps(queriedPayload) + " | " + words(queried))

        tools = try service(["screenshots": "image"])
        replies[look] = [richSkyshot]
        let capped = tools.handleToolCall("get_app_state", ["app": app, "max_elements": 2, "disable_diff": false])
        let cappedPayload = sent.last { $0.type == look }?.payload ?? [:]
        check("get_app_state with max_elements also forces disableDiff true even when disable_diff is false",
              !failed(capped) && cappedPayload["disableDiff"] as? Bool == true
                && words(capped).contains("[2 of 4 elements shown; raise max_elements or narrow the query for the rest]"),
              JSON.dumps(cappedPayload) + " | " + words(capped))

        tools = try service(["screenshots": "text"])
        replies[look] = [richSkyshot]
        _ = tools.handleToolCall("get_app_state", ["app": app])
        let plainPayload = sent.last { $0.type == look }?.payload ?? [:]
        _ = tools.handleToolCall("get_app_state", ["app": app, "disable_diff": false, "query": "   "])
        let blankQueryPayload = sent.last { $0.type == look }?.payload ?? [:]
        check("without query or max_elements (or with whitespace-only query), disableDiff stays as requested",
              plainPayload["disableDiff"] == nil && blankQueryPayload["disableDiff"] as? Bool == false,
              JSON.dumps(plainPayload) + " | " + JSON.dumps(blankQueryPayload))

        tools = try service()
        let badNarrowCalls: [[String: Any]] = [
            ["app": app, "query": String(repeating: "x", count: 201)],
            ["app": app, "query": 123],
            ["app": app, "max_elements": 0],
            ["app": app, "max_elements": -1],
            ["app": app, "max_elements": 1.5],
            ["app": app, "max_elements": "3"],
            ["app": app, "max_elements": true],
        ]
        let badResults = badNarrowCalls.map { tools.handleToolCall("get_app_state", $0) }
        check("invalid query or max_elements fails before the service is asked anything",
              badResults.allSatisfy(failed) && sent.isEmpty,
              "sent=\(sent.count) results=\(badResults.map { words($0) }.joined(separator: " | "))")

        // focus_app runs `open`, and `open` gives the app it starts all that it has itself.
        let keptOpener = Service.opener
        defer { Service.opener = keptOpener }
        var started: [(arguments: [String], environment: [String: String])] = []
        Service.opener = { arguments, environment in
            started.append((arguments, environment))
            return .finished(Shell.Result(status: 0, out: "", err: ""))
        }
        tools = try service()
        replies[Service.Request.frontmostWindow] = [["ok": true, "result": ["bundleIdentifier": "com.apple.TextEdit"]]]
        let raised = tools.handleToolCall("focus_app", ["app": app])
        let system = "/usr/bin:/bin:/usr/sbin:/sbin"
        let host = ["HOME": "/Users/u", "USER": "u", "LOGNAME": "u", "TMPDIR": "/tmp/u/", "PATH": "/agent/bin:/usr/bin",
                    "CLAUDE_CODE_SESSION_ID": "s", "ANTHROPIC_API_KEY": "k", "CUA_MCP_STATE_DIR": "/x",
                    "SHELL": "/bin/zsh", "LANG": "C", "NODE_OPTIONS": "--require /x.js"]
        check("focus_app gives `open` who the user is and where their files are, and nothing else this process was given",
              !failed(raised) && said(raised)["focused"] as? Bool == true
                && started.count == 1 && started[0].arguments == ["-b", "com.apple.TextEdit"]
                && started[0].environment == Shell.plainEnvironment()
                && Set(started[0].environment.keys).isSubset(of: ["HOME", "USER", "LOGNAME", "TMPDIR", "PATH"])
                && started[0].environment["PATH"] == system
                && Shell.plainEnvironment(from: host)
                    == ["HOME": "/Users/u", "USER": "u", "LOGNAME": "u", "TMPDIR": "/tmp/u/", "PATH": system]
                && Shell.plainEnvironment(from: ["HOME": "", "CLAUDECODE": "1"]) == ["PATH": system],
              "\(started.count) calls, \(started.first?.environment.keys.sorted() ?? [])")
        var child = "not run"
        if case .finished(let done) = Shell.launch(["/usr/bin/env"], environment: Shell.plainEnvironment(from: host)) {
            child = done.out
        }
        let names = Set(child.split(separator: "\n").map { String($0.prefix(while: { $0 != "=" })) })
        check("a program started with that environment has it, and not this process's own",
              names.isSubset(of: ["HOME", "USER", "LOGNAME", "TMPDIR", "PATH", "__CF_USER_TEXT_ENCODING"])
                && child.contains("HOME=/Users/u\n") && child.contains("PATH=\(system)\n")
                && !child.contains("CLAUDE") && !child.contains("ANTHROPIC") && !child.contains("NODE_OPTIONS"),
              names.sorted().joined(separator: " "))
    }

    static func typing() {
        func method(_ text: String, _ plain: Bool) -> String { Typing.method(for: text) { plain } }
        check("letters, digits and spaces are typed whatever the keyboard; the rest depends on it",
              method("hello 42\n", false) == "keys" && method("a, b!", true) == "keys" && method("a, b!", false) == "paste"
                && method("né", true) == "paste" && method("你好", true) == "paste" && method("", false) == "keys")
        func sources(_ kinds: [String]) -> Data {
            let held: [String: Any] = ["AppleSelectedInputSources": kinds.map { ["InputSourceKind": $0] }]
            return (try? PropertyListSerialization.data(fromPropertyList: held, format: .xml, options: 0)) ?? Data()
        }
        check("the keyboard is plain only when no input method is among the selected sources",
              Typing.asciiKeyboard(in: sources(["Keyboard Layout"]))
                && !Typing.asciiKeyboard(in: sources(["Keyboard Layout", "Input Mode"]))
                && !Typing.asciiKeyboard(in: sources(["Keyboard Layout", "Keyboard Input Method"]))
                && !Typing.asciiKeyboard(in: sources([])) && !Typing.asciiKeyboard(in: Data("not a plist".utf8)))
        check("the service's ways of asking for a session, and of saying a paste was not read, are known",
              Typing.needsSession("noActiveSession (-10011)") && Typing.needsSession("You must call `get_app_state` first")
                && Typing.needsSession("TextEdit is not active for this session") && !Typing.needsSession("element 5 is gone")
                && Typing.pasteUnread("The app did not read the clipboard") && !Typing.pasteUnread("no clipboard"))
        let action: [String: Any] = ["type": ["_0": "secret é"]]
        let kept = Typing.redacted("type_text", action) as? [String: Any] ?? [:]
        check("what was typed is logged by its length alone",
              kept.count == 2 && kept["redacted"] as? Bool == true
                && kept["length"] as? Int == JSON.dumps(action, ensureASCII: true).count
                && JSON.dumps(Typing.redacted("click", action)) == JSON.dumps(action), JSON.dumps(kept))

        let focused = "The focused UI element is "
        let tree = "0 window\n\t1 text area Value: hello\n\t10 button other\n\n\(focused)1 text area Value: hello"
        check("text is looked for in the focused element, or in the one that was named",
              StateText.shows(tree, "hello") == true && StateText.shows(tree, "nope") == false
                && StateText.shows(tree, "hello", element: "1") == true
                && StateText.shows(tree, "other", element: "1") == false
                && StateText.shows(tree, "other", element: "10") == true)
        check("and nothing is claimed when there is nothing to look for or nowhere to look",
              StateText.shows(tree, nil) == nil && StateText.shows(tree, "") == nil
                && StateText.shows(tree, "hello", element: "2") == nil
                && StateText.shows("0 window\n\t1 text area Value: hello", "hello") == nil)
        check("a changed element in a diff counts, and a value is compared the way a state shows it",
              StateText.shows("~\t\t1 text area Value: hi", "hi", element: "1") == true
                && StateText.shows("+\t1 text a\\nb", "a\nb", element: "1") == true
                && StateText.shows("\(focused)1 text a\\nb", "a\nb") == true)
    }

    // MARK: the two ways in

    static func commandLine() {
        var options = CommandLineTool.Options()
        let parsed = CommandLineTool.parse(["--call", "click", "--json={\"a\": 1}", "--screenshots", "text"],
                                           into: &options)
        check("the command line is read flag by flag, with a value after it or attached",
              parsed == nil && options.call == "click" && options.json == "{\"a\": 1}" && options.screenshots == "text")
        func problem(_ arguments: [String]) -> String {
            var options = CommandLineTool.Options()
            return CommandLineTool.parse(arguments, into: &options) ?? "(accepted)"
        }
        check("what nobody has is refused, and a flag that needs a value says so",
              problem(["--nope"]) == "unrecognized argument: --nope"
                && problem(["--screenshots", "video"]) != "(accepted)" && problem(["--call"]) != "(accepted)")
        func arguments(_ tool: String, _ json: String) -> String {
            let (given, problem) = CommandLineTool.toolArguments(tool, CommandLineTool.Options(json: json))
            return problem ?? JSON.dumps(given)
        }
        check("a tool's arguments are a JSON object, and its name one this engine knows",
              arguments("click", "{\"app\": \"TextEdit\"}") == "{\"app\": \"TextEdit\"}" && arguments("click", " ") == "{}"
                && arguments("click", "[1]") == "--json must be a JSON object"
                && arguments("click", "{") == "--json is not valid JSON"
                && arguments("browser_tabs", "{}") == "{}"
                && arguments("nope", "{}").hasPrefix("unknown tool 'nope'. Known: browser_claim_tab, "))
        let names = Catalogue.names
        let app = Catalogue.tools.filter { (($0["inputSchema"] as? [String: Any])?["required"] as? [String])?.first == "app" }
        let observing = Catalogue.tools.filter {
            (($0["inputSchema"] as? [String: Any])?["properties"] as? [String: Any])?["observe"] != nil
        }.compactMap { $0["name"] as? String }
        check("every tool in the catalogue can be called, and every tool that can be called is in it",
              Set(names) == Set(Service.handlers.keys).union(["computer_use_status"]) && names.count == Set(names).count,
              names.joined(separator: " "))
        check("a tool that works on an app requires one, and the ones that act can report the state after",
              app.count == names.count - 10 && observing.count == 9
                && !observing.contains("get_app_state") && !observing.contains("focus_app"),
              observing.joined(separator: " "))
        check("the browser tools are among them: no tool is left to the other engine",
              names.count == 21 && names.filter { $0.hasPrefix("browser_") }.count == 7)
    }

    static func stdio() {
        guard let service = try? Service() else {
            check("an MCP server can be made on the default policy", false)
            return
        }
        let server = StdioServer(service)
        func answer(_ method: String, _ params: [String: Any] = [:]) -> [String: Any] {
            (try? server.dispatch(method, params)) ?? ["threw": true]
        }
        let known = answer("initialize", ["protocolVersion": "2025-03-26"])
        let unknown = answer("initialize", ["protocolVersion": "1999-01-01"])
        check("initialize agrees to a protocol version it knows and offers its newest otherwise",
              known["protocolVersion"] as? String == "2025-03-26"
                && unknown["protocolVersion"] as? String == StdioServer.protocols[0]
                && answer("initialize")["protocolVersion"] as? String == StdioServer.protocols[0])
        check("and says who it is, what it offers and how to use it",
              JSON.dumps(known["serverInfo"]) == "{\"name\": \"codex-computer-use\", \"version\": \"\(Config.version)\"}"
                && JSON.dumps(known["capabilities"]) == "{\"tools\": {\"listChanged\": false}}"
                && known["instructions"] as? String == Catalogue.instructions)
        check("tools/list is the catalogue; ping, resources and prompts are answered empty",
              (answer("tools/list")["tools"] as? [[String: Any]])?.count == Catalogue.tools.count
                && answer("ping").isEmpty && JSON.dumps(answer("resources/list")) == "{\"resources\": []}"
                && JSON.dumps(answer("prompts/list")) == "{\"prompts\": []}")
        var refusal = ""
        do { _ = try server.dispatch("sampling/createMessage", [:]) } catch { refusal = service.message(of: error) }
        check("a method it does not have is refused by name", refusal == "method not found: sampling/createMessage")
        let called = answer("tools/call", ["name": "nope", "arguments": [String: Any]()])
        check("a tool that fails is an answer with isError, not a protocol error",
              called["isError"] as? Bool == true
                && ((called["content"] as? [[String: Any]])?.first?["text"] as? String) == "unknown tool: nope")

        // Left alone, a session lets go of the service. A request without an id is
        // handled and answered with nothing, so nothing is written to stdout here.
        final class Count {
            private let lock = NSLock()
            private var value = 0
            func add() { lock.lock(); value += 1; lock.unlock() }
            var now: Int { lock.lock(); defer { lock.unlock() }; return value }
        }
        let rests = Count()
        let resting = StdioServer(service, idle: 0.2, rest: { rests.add() })
        let worker = Thread { resting.work() }
        worker.start()
        usleep(700_000)
        let untouched = rests.now
        resting.put(["method": "ping"])
        usleep(900_000)
        let once = rests.now
        usleep(700_000)
        let still = rests.now
        resting.put(["method": "ping"])
        usleep(900_000)
        let twice = rests.now
        resting.put(nil)
        let never = Count()
        let awake = StdioServer(service, idle: 0, rest: { never.add() })
        let other = Thread { awake.work() }
        other.start()
        awake.put(["method": "ping"])
        usleep(600_000)
        awake.put(nil)
        check("a session asked nothing for a while lets go of the service: not before it was asked anything, once, and again after the next request",
              untouched == 0 && once == 1 && still == 1 && twice == 2, "\(untouched) \(once) \(still) \(twice)")
        check("with an idle time of 0 it never does; the time is CUA_STDIO_IDLE in seconds, 600 unless it says otherwise",
              never.now == 0 && StdioServer.idleSeconds([:]) == 600 && StdioServer.idleSeconds(["CUA_STDIO_IDLE": "0"]) == 0
                && StdioServer.idleSeconds(["CUA_STDIO_IDLE": " 45 "]) == 45
                && StdioServer.idleSeconds(["CUA_STDIO_IDLE": "soon"]) == 600
                && StdioServer.idleSeconds(["CUA_STDIO_IDLE": "-5"]) == 0
                && StdioServer.idleSeconds(["CUA_STDIO_IDLE": "1e300"]) == Int(Daemon.longestIdle))
    }

    /// A daemon in this process, listening in the scratch state folder. The second
    /// value waits for it to leave and gives the status it left with.
    private static func resident(_ handle: @escaping ([String: Any]) -> [String: Any]) -> (Bool, () -> Int32?) {
        let resident = Daemon.Resident(handle: handle, log: { _ in })
        let gone = DispatchSemaphore(value: 0)
        var status: Int32?
        Thread.detachNewThread {
            status = resident.run()
            gone.signal()
        }
        let deadline = Date().addingTimeInterval(3)
        while Daemon.ping() == nil, Date() < deadline { usleep(20_000) }
        return (Daemon.ping() != nil, { gone.wait(timeout: .now() + 6) == .success ? status : nil })
    }

    static func daemon() {
        defer { setenv("CUA_DAEMON_IDLE", "30", 1) }
        check("how long a daemon lingers is read leniently, and 0 turns it off",
              Daemon.idleSeconds(["CUA_DAEMON_IDLE": "0"]) == 0 && Daemon.idleSeconds(["CUA_DAEMON_IDLE": "-5"]) == 0
                && Daemon.idleSeconds(["CUA_DAEMON_IDLE": "2.9"]) == 2 && Daemon.idleSeconds(["CUA_DAEMON_IDLE": "soon"]) == 600
                && Daemon.idleSeconds(["CUA_DAEMON_IDLE": "inf"]) == 600 && Daemon.idleSeconds([:]) == 600)
        let base = ["CUA_MCP_POLICY": "/a", "CODEX_HOME": "/b", "PATH": "/usr/bin"]
        func with(_ more: [String: String]) -> String { Daemon.settings(base.merging(more) { _, given in given }) }
        check("its settings are what changes a call's outcome, kept as a digest and never as the values",
              with([:]) == with(["PATH": "/other", "HOME": "/x", "CUA_DAEMON_IDLE": "5"])
                && with([:]) != with(["CUA_MCP_POLICY": "/c"]) && with([:]) != with(["NODE_REPL_X": "1"])
                && with([:]) != with(["SKY_CUA_X": "1"]) && with([:]).count == 64 && !with([:]).contains("/a"))

        guard Connection.address(Daemon.socketPath()) != nil else {
            Terminal.out("SKIP the daemon itself: the scratch folder is too deep for a unix socket")
            return
        }
        var requests: [[String: Any]] = []
        let entered = DispatchSemaphore(value: 0), release = DispatchSemaphore(value: 0)
        let (listening, left) = resident { request in
            requests.append(request)
            if request["tool"] as? String == "slow" {
                entered.signal()
                release.wait()
            }
            return ["payload": ["tool": request["tool"] ?? NSNull(), "isError": false] as [String: Any]]
        }
        // Without a daemon to find, a call would start one of its own: stop here instead.
        guard listening else {
            check("a daemon listens in the state folder", false)
            return
        }
        var info = stat()
        let mode = stat(Daemon.socketPath(), &info) == 0 ? Int(info.st_mode & 0o777) : 0
        check("the daemon's socket is its user's alone", mode == 0o600, String(mode, radix: 8))
        let pinged = Daemon.ping()
        check("it says who it is when asked",
              pinged?["pid"] as? Int == Int(getpid()) && pinged?["idle"] as? Int == 30
                && Daemon.report() == "running (pid \(getpid()))", JSON.dumps(pinged))
        let answered = try? Daemon.call(["tool": "quick", "arguments": ["a": 1]])
        check("a call is handed to it and its answer handed back",
              (answered?["payload"] as? [String: Any])?["tool"] as? String == "quick" && requests.count == 1
                && (requests.first?["arguments"] as? [String: Any])?["a"] as? Int == 1, JSON.dumps(answered))

        var slow: [String: Any]?
        let finished = DispatchSemaphore(value: 0)
        Thread.detachNewThread {
            slow = try? Daemon.call(["tool": "slow", "arguments": [String: Any]()])
            finished.signal()
        }
        let inside = entered.wait(timeout: .now() + 3) == .success
        let second = try? Daemon.call(["tool": "second", "arguments": [String: Any]()])
        release.signal()
        let done = finished.wait(timeout: .now() + 3) == .success
        check("while it serves one caller the next is turned away at once, to do the work itself",
              inside && second == nil && done && slow != nil && requests.count == 2)
        setenv("CUA_SELFTEST_OTHER", "1", 1)
        let foreign = try? Daemon.call(["tool": "third", "arguments": [String: Any]()])
        unsetenv("CUA_SELFTEST_OTHER")
        check("so is a caller under other settings", foreign == nil && requests.count == 2)
        let rival = Daemon.Resident(handle: { _ in [:] }, log: { _ in }).run()
        check("a second daemon for the same state leaves at once and takes nothing over",
              rival == 0 && Daemon.ping()?["pid"] as? Int == Int(getpid()))

        var stale: [String: Any]?
        if let connection = Daemon.connect() {
            connection.limit(3)
            if connection.send(["tool": "fourth", "build": "another build", "settings": Daemon.settings()]) {
                stale = connection.receive()
            }
            connection.close()
        }
        let status = left()
        check("a caller from another build is turned away, and the daemon makes room for that build's own",
              stale?["refused"] as? String == "stale" && status == 0 && requests.count == 2 && Daemon.ping() == nil
                && !FileManager.default.fileExists(atPath: Daemon.socketPath()), JSON.dumps(stale))
        check("with nobody listening there is nothing to stop",
              !Daemon.stop() && Daemon.report() == "not running")

        let (again, leftAgain) = resident { _ in [:] }
        let stopped = again && Daemon.stop()
        check("a daemon leaves when it is told to", stopped && leftAgain() == 0 && Daemon.ping() == nil)
        setenv("CUA_DAEMON_IDLE", "1", 1)
        let (idle, leftIdle) = resident { _ in [:] }
        check("and by itself once nobody has called for long enough", idle && leftIdle() == 0 && Daemon.ping() == nil)
        setenv("CUA_DAEMON_IDLE", "0", 1)
        let off = try? Daemon.call(["tool": "fifth", "arguments": [String: Any]()])
        check("turned off, there is no daemon to start or to ask",
              off == nil && Daemon.report() == "off (CUA_DAEMON_IDLE=0)"
                && Daemon.Resident(handle: { _ in [:] }, log: { _ in }).run() == 1 && Daemon.ping() == nil)
        setenv("CUA_DAEMON_IDLE", "30", 1)

        // A listener that accepts a request and goes away without answering it.
        unlink(Daemon.socketPath())
        guard let listener = Connection.with(Daemon.socketPath(), { bind($0, $1, $2) }), listen(listener, 1) == 0 else {
            check("a socket can be bound in the state folder", false)
            return
        }
        Thread.detachNewThread {
            let accepted = accept(listener, nil, nil)
            guard accepted >= 0 else { return }
            let peer = Connection(accepted)
            _ = peer.receive()
            _ = peer.send(["accepted": true])
            peer.close()
        }
        var lost = false
        do { _ = try Daemon.call(["tool": "sixth", "arguments": [String: Any]()]) } catch is Daemon.Lost { lost = true } catch {}
        Darwin.close(listener)
        unlink(Daemon.socketPath())
        check("a daemon that goes after accepting a call leaves the caller told, not trying again", lost)
    }
}
