import Foundation

/// The approval dialog of the policy's "ask" mode.
///
/// A dialog on the screen reaches the user whichever way the tool was called. CUA
/// Console draws it when that app is installed: it can show the target's icon and
/// count the time down. Without the app, or when the app cannot ask, `osascript`
/// shows a plain system dialog instead.
///
/// Who draws the dialog changes nothing about the rules, which stay in this process:
/// the default button is "Deny" (a stray Return or Esc never approves), no answer in
/// time is a refusal, and while the dialog is open a lock file makes every engine
/// process refuse to act, so an agent cannot use these tools to click its own approval.
enum Dialog {
    enum Answer: String {
        case deny, temporary, always, timeout, unavailable
    }

    struct Words {
        let title: String
        let buttons: (String, String, String)
        let minutes: (String, String)
        let hours: (String, String)
        let app: (String, String) -> String
        let read: (String) -> String
        let write: (String) -> String
        let risk: (String) -> String
        let footer: (String) -> String
    }

    static let texts: [String: Words] = [
        "zh": Words(
            title: "Codex Computer Use 授权",
            buttons: ("拒绝", "允许 %@", "始终允许"),
            minutes: ("%d 分钟", "%d 分钟"),
            hours: ("%d 小时", "%d 小时"),
            app: { "AI 想通过 Computer Use 操作「\($0)」（\($1)）。" },
            read: { "AI 想读取网站 \($0) 的页面内容。" },
            write: { "AI 想在网站 \($0) 上点击、跳转或占用标签页（也包括读取页面）。" },
            risk: { "风险等级：\($0)" },
            footer: { "「允许 \($0)」期间不再询问这一项（命令行调用和其他会话也算）；"
                + "「始终允许」会把它写进允许名单。弹窗期间所有操作都会暂停。" }),
        "en": Words(
            title: "Codex Computer Use approval",
            buttons: ("Deny", "Allow for %@", "Always allow"),
            minutes: ("%d minute", "%d minutes"),
            hours: ("%d hour", "%d hours"),
            app: { "An AI agent wants to control \"\($0)\" (\($1)) through Computer Use." },
            read: { "An AI agent wants to read pages on \($0)." },
            write: { "An AI agent wants to click, navigate or hold tabs on \($0) (reading pages included)." },
            risk: { "Risk level: \($0)" },
            footer: { "\"Allow for \($0)\" stops the asking for that long (CLI calls and other "
                + "sessions included); \"Always allow\" puts it on the allow list. "
                + "Nothing runs while this is open." }),
    ]

    /// argv: message, title, deny, allow once, always allow, seconds before giving up.
    static let script = [
        "on run argv",
        "activate",
        "set reply to display dialog (item 1 of argv) with title (item 2 of argv)"
            + " buttons {item 3 of argv, item 4 of argv, item 5 of argv}"
            + " default button 1 cancel button 1 with icon caution"
            + " giving up after ((item 6 of argv) as integer)",
        "if gave up of reply then return \"gave-up\"",
        "return button returned of reply",
        "end run",
    ]

    private static var read: String?

    /// "zh" when the macOS UI language is Chinese, else "en" (read once).
    static func language() -> String {
        if let read { return read }
        let out = Shell.run(["/usr/bin/defaults", "read", "-g", "AppleLanguages"], timeout: 5)?.out ?? ""
        let found = language(in: out)
        read = found
        return found
    }

    static func language(in listed: String) -> String {
        let edges = CharacterSet(charactersIn: " \",")
        let first = listed.split(whereSeparator: \.isNewline).map(String.init)
            .first { !$0.trimmingCharacters(in: CharacterSet(charactersIn: " \",()")).isEmpty }
            .map { $0.trimmingCharacters(in: edges) } ?? ""
        return first.lowercased().hasPrefix("zh") ? "zh" : "en"
    }

    static var words: Words { texts[language()] ?? texts["en"]! }

    /// "30 分钟" / "2 hours": whole hours when they divide evenly.
    static func duration(_ minutes: Int, _ words: Words = words) -> String {
        let (count, unit) = minutes % 60 == 0 ? (minutes / 60, words.hours) : (minutes, words.minutes)
        return (count != 1 ? unit.1 : unit.0).replacingOccurrences(of: "%d", with: String(count))
    }

    static func buttons(_ minutes: Int, _ words: Words = words) -> [String] {
        [words.buttons.0, words.buttons.1.replacingOccurrences(of: "%@", with: duration(minutes, words)),
         words.buttons.2]
    }

    private static func text(_ value: Any?) -> String? {
        guard JSON.truthy(value) else { return nil }
        if case .string(let held) = JSON.kind(value) { return held }
        return JSON.dumps(value)
    }

    /// The dialog's text for a subject: {"kind": "app", "name", "id", "warning",
    /// "risk"} or {"kind": "read" | "write", "host"}.
    static func message(_ subject: [String: Any], minutes: Int = 30, _ words: Words = words) -> String {
        func held(_ key: String) -> String { (subject[key] as? String) ?? "" }
        var lines: [String]
        switch held("kind") {
        case "read": lines = [words.read(held("host"))]
        case "write": lines = [words.write(held("host"))]
        default: lines = [words.app(held("name"), held("id"))]
        }
        if let warning = text(subject["warning"]) { lines.append(warning) }
        if let risk = text(subject["risk"]) { lines.append(words.risk(risk)) }
        return (lines + ["", words.footer(duration(minutes, words))]).joined(separator: "\n")
    }

    /// One of the five answers, from a dialog on the screen. `subject` is what
    /// `message` takes; an app may also carry "path", for its icon.
    static func ask(_ subject: [String: Any], timeout: Int = 120, minutes: Int = 30) -> Answer {
        ApprovalLock.hold(for: timeout)
        defer { ApprovalLock.release() }
        return consoleAnswer(consoleHelper(), subject, timeout: timeout, minutes: minutes)
            ?? systemDialog(message(subject, minutes: minutes), timeout, minutes)
    }

    /// The plain system dialog. A variable so that a test can stand in for it: no
    /// test may put a real dialog on the screen.
    static var systemDialog: (_ text: String, _ timeout: Int, _ minutes: Int) -> Answer = { text, timeout, minutes in
        let labels = buttons(minutes)
        var arguments = ["/usr/bin/osascript"]
        for line in script { arguments += ["-e", line] }
        arguments += [text, words.title] + labels + [String(timeout)]
        guard let done = Shell.run(arguments, timeout: TimeInterval(timeout + 30), keepError: true) else {
            return .unavailable
        }
        return answer(done.status, done.out, done.err, labels)
    }

    static func answer(_ status: Int32, _ out: String, _ err: String, _ labels: [String]) -> Answer {
        if status != 0 {
            // -128 is "User canceled": the Deny button doubles as the cancel button.
            return err.contains("-128") ? .deny : .unavailable
        }
        let reply = out.trimmingCharacters(in: .whitespacesAndNewlines)
        if reply == "gave-up" { return .timeout }
        if reply == labels[1] { return .temporary }
        return reply == labels[2] ? .always : .deny
    }

    // MARK: the dialog drawn by CUA Console

    static let consoleApp = "CUA Console.app"
    /// What the app's Info.plist must say under CUAApprovalPrompt before it is asked:
    /// an older build knows no `--approve` and would open its main window instead.
    static let promptProtocol = 1
    /// How long the app may take beyond the dialog's own timeout before it is given up on.
    static var promptGrace: TimeInterval = 20

    /// Where a CUA Console may be: the copy this program was started from first, then
    /// the two places an app is installed to. A variable for the same reason as
    /// `systemDialog`.
    static var consoleBundles: () -> [String] = {
        var found: [String] = []
        var path = Config.entry
        while path.count > 1 {
            if path.hasSuffix(".app") { found.append(path); break }
            path = (path as NSString).deletingLastPathComponent
        }
        for folder in [Config.home + "/Applications", "/Applications"] {
            let candidate = folder + "/" + consoleApp
            if !found.contains(candidate) { found.append(candidate) }
        }
        return found
    }

    /// The executable of a CUA Console that can ask, or nil.
    static func consoleHelper() -> String? {
        for bundle in consoleBundles() {
            let info = Config.bundleInfo(bundle)
            guard info["CFBundleIdentifier"] as? String == Config.consoleBundleID,
                  case .int(let spoken) = JSON.kind(info["CUAApprovalPrompt"]), spoken == promptProtocol else { continue }
            let binary = bundle + "/Contents/MacOS/" + ((info["CFBundleExecutable"] as? String) ?? "")
            if Config.isFile(binary), FileManager.default.isExecutableFile(atPath: binary) { return binary }
        }
        return nil
    }

    /// What the user told CUA Console's dialog, or nil when it could not ask.
    ///
    /// nil sends the question to the system dialog. Anything the app says other than
    /// one of the four answers counts as not having asked; so does a failure to
    /// start. Only when it stays past its own timeout is that taken as nobody
    /// answering, because the dialog was on the screen all that time.
    static func consoleAnswer(_ binary: String?, _ subject: [String: Any], timeout: Int = 120,
                              minutes: Int = 30) -> Answer? {
        guard let binary else { return nil }
        var request = subject
        request["timeout"] = timeout
        request["minutes"] = minutes
        request["language"] = language()
        let asked = Shell.launch([binary, "--approve"], input: Data(JSON.dumps(request, ensureASCII: true).utf8),
                                 timeout: TimeInterval(timeout) + promptGrace)
        switch asked {
        case .timedOut: return .timeout
        case .failed: return nil
        case .finished(let done):
            guard done.status == 0,
                  let last = done.out.trimmingCharacters(in: .whitespacesAndNewlines)
                      .split(whereSeparator: \.isNewline).last,
                  let said = JSON.object(String(last))?["answer"] as? String,
                  let answer = Answer(rawValue: said), answer != .unavailable else { return nil }
            return answer
        }
    }
}

extension ApprovalLock {
    /// Take the lock for a dialog that gives up after `timeout` seconds.
    static func hold(for timeout: Int) {
        try? FileManager.default.createDirectory(
            atPath: (path as NSString).deletingLastPathComponent, withIntermediateDirectories: true)
        let lock: [String: Any] = ["pid": Int(getpid()), "until": Date().timeIntervalSince1970 + Double(timeout) + 60]
        try? JSON.dumps(lock).write(toFile: path, atomically: false, encoding: .utf8)
    }

    static func release() {
        try? FileManager.default.removeItem(atPath: path)
    }
}

/// The policy file as a document: read as it is written, changed in one place, and
/// put back whole in one step.
enum PolicyFile {
    /// The order the settings are written in: the defaults', then whatever else it holds.
    static let order = ["mode", "allow", "deny", "approvals", "audit", "screenshots", "screenshots_keep",
                        "screen_deny", "browser"]

    /// What the policy file holds. No file is an empty object: the defaults apply.
    static func stored() throws -> OrderedJSON {
        let path = Config.policyPath()
        guard Config.isFile(path) else { return .object([]) }
        guard let text = Files.text(path), let held = OrderedJSON.parse(text) else {
            throw EngineError.fatal("codex-computer-use: cannot read policy \(path): it is not valid JSON")
        }
        guard case .object = held else {
            throw EngineError.fatal("codex-computer-use: policy \(path) does not hold a JSON object")
        }
        return held
    }

    /// The text a policy object makes in the file, and the policy it stands for.
    /// Throws for an object the engine would refuse to start on, and for a list or
    /// setting of the wrong kind, which the engine would quietly read as empty or as
    /// the default.
    static func text(of stored: OrderedJSON) throws -> (String, Policy) {
        guard case .object(let pairs) = stored, let plain = stored.plain as? [String: Any] else {
            throw EngineError.fatal("codex-computer-use: a policy is a JSON object")
        }
        for key in ["allow", "deny", "screen_deny"] {
            let entries = plain[key] ?? [Any]()
            guard let list = entries as? [Any], list.allSatisfy({ $0 is String }) else {
                throw EngineError.fatal("codex-computer-use: policy.\(key) must be a list of app names "
                    + "or bundle identifiers")
            }
        }
        if let screenshots = plain["screenshots"],
           !["image", "text", "both", "off"].contains((screenshots as? String) ?? "") {
            throw EngineError.fatal("codex-computer-use: policy.screenshots must be image|text|both|off, "
                + "got \(JSON.dumps(screenshots))")
        }
        for key in ["audit", "approvals"] where plain[key] != nil && !(plain[key] is [String: Any]) {
            throw EngineError.fatal("codex-computer-use: policy.\(key) must be an object")
        }
        let policy = try Policy.from(plain)
        let ordered = order.compactMap { key in pairs.first { $0.key == key } }
            + pairs.filter { !order.contains($0.key) }
        return (OrderedJSON.object(ordered).dumps() + "\n", policy)
    }

    /// `stored` with `entry` on one of its lists (`allow`, or `read` / `write` under
    /// `browser`, the `section`), everything else left alone; nil when it is on it already.
    static func adding(_ entry: String, to name: String, section: String? = nil,
                       in stored: OrderedJSON) throws -> OrderedJSON? {
        var stored = stored, holder = stored
        if let section {
            holder = stored[section] ?? .object([])
            guard case .object = holder else {
                throw EngineError.fatal("codex-computer-use: policy.\(section) must be an object")
            }
        }
        guard case .array(var entries) = holder[name] ?? .array([]) else {
            throw EngineError.fatal("codex-computer-use: policy.\(name) must be a list")
        }
        let known = entries.map { item -> String in
            if case .string(let text) = item { return PythonText.lower(text) }
            return PythonText.lower(item.dumps())
        }
        let wanted = PythonText.lower(entry)
        if known.contains(where: { PythonText.equals($0, wanted) }) { return nil }
        entries.append(.string(entry))
        holder.set(name, .array(entries))
        if let section { stored.set(section, holder) } else { stored = holder }
        return stored
    }

    /// Add `entry` to one list in the policy file, in one step, and return the policy
    /// the file then stands for. Nothing is written when it is there already, or when
    /// the file with the entry in it would be refused.
    @discardableResult
    static func add(_ entry: String, to name: String, section: String? = nil) throws -> Policy {
        let held = try stored()
        guard let changed = try adding(entry, to: name, section: section, in: held) else {
            return try Policy.from(held.plain)
        }
        let (text, policy) = try text(of: changed)
        let path = Config.policyPath(), folder = (path as NSString).deletingLastPathComponent
        try FileManager.default.createDirectory(atPath: folder.isEmpty ? "." : folder, withIntermediateDirectories: true)
        try replace(path, with: text)
        return policy
    }

    /// The whole text into a file beside it, then that file in its place.
    static func replace(_ path: String, with text: String) throws {
        let temporary = path + ".tmp"
        try text.write(toFile: temporary, atomically: false, encoding: .utf8)
        guard rename(temporary, path) == 0 else {
            throw EngineError.runtime("cannot write \(path): \(String(cString: strerror(errno)))")
        }
    }
}

extension Approvals {
    /// Record {"until": epoch} for `key`, dropping the ones that have run out.
    static func save(_ key: String, _ decision: [String: Any]) throws {
        var held: [String: Any] = load().filter { active($0.value) }
        held[key] = decision
        try PolicyFile.replace(Config.approvalsPath(), with: JSON.dumps(held, indent: 2, ensureASCII: true))
    }
}
