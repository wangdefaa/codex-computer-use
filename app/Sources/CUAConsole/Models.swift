import AppKit
import CUAEngine
import Foundation

/// The settings of a policy this app edits. Keys it does not know stay in the file.
struct PolicyDraft: Equatable {
    static let modes = ["allowlist", "ask", "open"]
    static let screenshotModes = ["image", "text", "both", "off"]
    /// In the top-level deny list this entry turns the browser tools off.
    static let browserEntry = "browser"

    var mode = "allowlist"
    var allow: [String] = []
    var deny: [String] = []
    var screenDeny: [String] = []
    var browserOff = false
    var browserRead: [String] = []
    var browserWrite: [String] = []
    var browserDeny: [String] = []
    var screenshots = "image"
    var screenshotsKeep = 50
    var auditEnabled = true
    var approvalsPersist = true
    var approvalsTimeout = 120
    var approvalsMinutes = 30

    init() {}

    /// From the policy as the engine reads it: defaults filled in, hosts normalised.
    init(policy: [String: Any]) {
        mode = policy["mode"] as? String ?? mode
        allow = policy["allow"] as? [String] ?? []
        let denied = policy["deny"] as? [String] ?? []
        browserOff = denied.contains { $0.lowercased() == Self.browserEntry }
        deny = denied.filter { $0.lowercased() != Self.browserEntry }
        screenDeny = policy["screen_deny"] as? [String] ?? []
        let browser = policy["browser"] as? [String: Any] ?? [:]
        browserRead = browser["read"] as? [String] ?? []
        browserWrite = browser["write"] as? [String] ?? []
        browserDeny = browser["deny"] as? [String] ?? []
        screenshots = policy["screenshots"] as? String ?? screenshots
        screenshotsKeep = policy["screenshots_keep"] as? Int ?? screenshotsKeep
        let audit = policy["audit"] as? [String: Any] ?? [:]
        auditEnabled = audit["enabled"] as? Bool ?? true
        let approvals = policy["approvals"] as? [String: Any] ?? [:]
        approvalsPersist = approvals["persist"] as? Bool ?? true
        approvalsTimeout = approvals["timeout"] as? Int ?? approvalsTimeout
        approvalsMinutes = approvals["temporary_minutes"] as? Int ?? approvalsMinutes
    }

    /// Take over the entries a newer reading of the file has gained on its lists.
    ///
    /// The engine adds to them by itself, when the user answers its dialog with
    /// "always allow". An edit in progress must not lose that entry on its way to
    /// being saved, so whatever `new` lists beyond `old` is added here as well.
    mutating func adopt(additionsIn new: PolicyDraft, since old: PolicyDraft) {
        func added(_ path: WritableKeyPath<PolicyDraft, [String]>) {
            let known = Set((old[keyPath: path] + self[keyPath: path]).map { $0.lowercased() })
            self[keyPath: path] += new[keyPath: path].filter { !known.contains($0.lowercased()) }
        }
        for path in [\PolicyDraft.allow, \.deny, \.screenDeny,
                     \.browserRead, \.browserWrite, \.browserDeny] {
            added(path)
        }
    }

    /// The stored policy with this draft's settings put in.
    func merged(into stored: [String: Any]) -> [String: Any] {
        var policy = stored
        policy["mode"] = mode
        policy["allow"] = allow
        policy["deny"] = deny + (browserOff ? [Self.browserEntry] : [])
        policy["screen_deny"] = screenDeny
        policy["browser"] = ["read": browserRead, "write": browserWrite, "deny": browserDeny]
        policy["screenshots"] = screenshots
        policy["screenshots_keep"] = screenshotsKeep
        var audit = stored["audit"] as? [String: Any] ?? [:]
        audit["enabled"] = auditEnabled
        policy["audit"] = audit
        var approvals = stored["approvals"] as? [String: Any] ?? [:]
        approvals["persist"] = approvalsPersist
        // A key of earlier versions: the question is always asked on screen now.
        approvals["prompt"] = nil
        approvals["timeout"] = approvalsTimeout
        approvals["temporary_minutes"] = approvalsMinutes
        policy["approvals"] = approvals
        return policy
    }
}

/// One remembered answer to "may Computer Use …?".
struct Approval: Identifiable, Equatable {
    var key: String
    var isSite: Bool
    var target: String
    var level: String?
    var always: Bool
    var until: Date?
    var active: Bool
    var id: String { key }

    init?(_ object: [String: Any]) {
        guard let key = object["key"] as? String else { return nil }
        self.key = key
        isSite = (object["kind"] as? String) == "browser"
        target = object["target"] as? String ?? key
        level = object["level"] as? String
        always = object["always"] as? Bool ?? false
        until = (object["until"] as? Double).map { Date(timeIntervalSince1970: $0) }
        active = object["active"] as? Bool ?? false
    }
}

extension Approval {
    /// "always", "until 14:32" or "expired", with the colour that goes with it.
    var expiry: (text: String, symbol: String, live: Bool) {
        if always { return (L("始终允许", "Always"), "infinity", true) }
        guard let until else { return ("—", "clock", false) }
        let sameDay = Calendar.current.isDateInToday(until)
        let time = until.formatted(date: sameDay ? .omitted : .abbreviated, time: .shortened)
        return active ? (L("到 \(time)", "Until \(time)"), "clock", true)
                      : (L("已过期", "Expired"), "clock.badge.xmark", false)
    }
}

/// One line of the audit log.
struct AuditRecord: Identifiable {
    enum Kind: String, CaseIterable { case action, refused, approval, policy, other }

    let id: Int
    let time: Date?
    let event: String
    let kind: Kind
    let tool: String
    let subject: String
    /// True when the subject is a site rather than an app.
    let isSite: Bool
    /// For an approval: whether the user said yes.
    let granted: Bool
    let detail: String

    private static let stamp: ISO8601DateFormatter = {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime]
        return formatter
    }()

    init?(line: Substring, number: Int) {
        guard let data = line.data(using: .utf8),
              let record = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let event = record["event"] as? String else { return nil }
        id = number
        self.event = event
        time = (record["ts"] as? String).flatMap { Self.stamp.date(from: $0) }
        tool = record["tool"] as? String ?? ""
        var named = (record["app"] ?? record["host"] ?? record["target"]) as? String
            ?? (record["display_name"] as? String ?? "")
        // An approval for a site is stored under "browser:<level>:<host>".
        var level = ""
        if named.hasPrefix("browser:") {
            let parts = named.dropFirst("browser:".count).split(separator: ":", maxSplits: 1)
            if parts.count == 2 {
                level = parts[0] == "write" ? L("点击与跳转", "click and navigate") : L("读取页面", "read pages")
                named = String(parts[1])
            }
        }
        subject = named
        isSite = record["host"] != nil || !level.isEmpty
        granted = ["temporary", "always"].contains(record["answer"] as? String ?? "")
        switch event {
        case "action", "browser_action", "frontmost_window": kind = .action
        case "refused": kind = .refused
        case "approval", "approval_revoked": kind = .approval
        case "policy_written", "policy_reloaded", "allow_listed": kind = .policy
        default: kind = .other
        }
        let described = Self.describe(record, event: event)
        detail = [level, described].filter { !$0.isEmpty }.joined(separator: " · ")
    }

    private static func describe(_ record: [String: Any], event: String) -> String {
        if let reason = record["reason"] as? String { return reason }
        if let answer = record["answer"] as? String { return answerName(answer) }
        if event == "app_authorised" { return record["display_name"] as? String ?? "" }
        if event == "allow_listed" {
            switch record["list"] as? String ?? "" {
            case "browser.read": return L("写进可读取的网站", "onto the sites that may be read")
            case "browser.write": return L("写进可操作的网站", "onto the sites that may be driven")
            default: return L("写进允许的应用", "onto the allowed apps")
            }
        }
        if event.hasPrefix("policy_") { return (record["mode"] as? String).map { "mode: \($0)" } ?? "" }
        var parts: [String] = []
        if let method = record["method"] as? String { parts.append(method) }
        if let arguments = record["arguments"],
           let data = try? JSONSerialization.data(withJSONObject: arguments, options: [.sortedKeys]) {
            parts.append(String(decoding: data, as: UTF8.self))
        }
        if let tab = record["tab"] { parts.append("tab \(tab)") }
        return parts.joined(separator: "  ")
    }
}

/// What the user said to an approval dialog, as the engine records it.
func answerName(_ answer: String) -> String {
    switch answer {
    case "temporary": return L("临时放行", "Allowed for a while")
    case "always": return L("始终允许", "Always allowed")
    case "deny": return L("拒绝", "Denied")
    case "timeout": return L("无人应答，按拒绝处理", "Nobody answered: treated as no")
    case "unavailable": return L("弹窗无法显示，按拒绝处理", "The dialog could not be shown: treated as no")
    default: return answer
    }
}

/// An app on this Mac that can be put on a list.
struct InstalledApp: Identifiable, Hashable {
    let bundleID: String
    let name: String
    let path: String
    var id: String { bundleID }
}

enum AppCatalog {
    /// Apps in the usual folders, plus whatever is running from elsewhere.
    static func scan(excluding own: String) -> [InstalledApp] {
        let files = FileManager.default
        let home = files.homeDirectoryForCurrentUser.path
        var folders = ["/Applications", "/System/Applications", home + "/Applications"]
        for folder in folders {
            let inside = (try? files.contentsOfDirectory(atPath: folder)) ?? []
            folders += inside.filter { !$0.hasSuffix(".app") && !$0.hasPrefix(".") }
                .map { folder + "/" + $0 }
        }
        var paths = ["/System/Library/CoreServices/Finder.app"]
        for folder in folders {
            let inside = (try? files.contentsOfDirectory(atPath: folder)) ?? []
            paths += inside.filter { $0.hasSuffix(".app") }.map { folder + "/" + $0 }
        }
        paths += NSWorkspace.shared.runningApplications
            .filter { $0.activationPolicy == .regular }
            .compactMap { $0.bundleURL?.path }
        var found: [String: InstalledApp] = [:]
        for path in paths {
            guard let bundleID = Bundle(path: path)?.bundleIdentifier,
                  bundleID.lowercased() != own.lowercased(),
                  found[bundleID.lowercased()] == nil else { continue }
            var name = files.displayName(atPath: path)
            if name.hasSuffix(".app") { name.removeLast(4) }
            found[bundleID.lowercased()] = InstalledApp(bundleID: bundleID, name: name, path: path)
        }
        return found.values.sorted { $0.name.localizedStandardCompare($1.name) == .orderedAscending }
    }

    /// A list entry is a bundle identifier or an app name.
    static func find(_ entry: String, in apps: [InstalledApp]) -> InstalledApp? {
        let wanted = entry.lowercased()
        return apps.first { $0.bundleID.lowercased() == wanted }
            ?? apps.first { $0.name.lowercased() == wanted }
    }

    static func icon(_ app: InstalledApp?) -> NSImage {
        if let app { return NSWorkspace.shared.icon(forFile: app.path) }
        return NSImage(systemSymbolName: "app.dashed", accessibilityDescription: nil) ?? NSImage()
    }
}

/// `github.com` out of whatever was typed or pasted; "" when there is no host in it.
func hostPattern(_ typed: String) -> String {
    var text = typed.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    if text == "*" { return text }
    if text.contains("://") { text = URLComponents(string: text)?.host ?? "" }
    if let slash = text.firstIndex(of: "/") { text = String(text[..<slash]) }
    return text.trimmingCharacters(in: CharacterSet(charactersIn: "."))
}

// MARK: runtime

/// Where a runtime on disk came from, as `--fetch-vendor` recorded it.
struct Provenance: Equatable {
    var version: String
    var fetchedAt: String
    var verified: Bool
    var signatureChecked: Bool

    init?(_ object: Any?) {
        guard let object = object as? [String: Any],
              let version = object["version"] as? String else { return nil }
        self.version = version
        fetchedAt = String((object["fetchedAt"] as? String ?? "").prefix(10))
        verified = object["verified"] as? Bool ?? false
        signatureChecked = object["signatureChecked"] as? Bool ?? false
    }
}

/// `--manage vendor`: the OpenAI runtime this Mac runs Computer Use with.
struct RuntimeInfo: Equatable {
    struct Kept: Equatable {
        var path: String
        var version: String
        var provenance: Provenance?
    }

    var tree: String?
    var home = ""
    var servicePath: String?
    /// The service's name as macOS shows it, e.g. in System Settings.
    var serviceName = ""
    var serviceVersion = ""
    var serviceBuild = ""
    var provenance: Provenance?
    var previous: Kept?
    var verified: [String] = []
    var copySource: String?
    var feed = ""

    var installed: Bool { tree != nil }

    init() {}

    init(_ object: [String: Any]) {
        tree = object["inUse"] as? String
        home = object["home"] as? String ?? ""
        let service = object["service"] as? [String: Any] ?? [:]
        servicePath = service["path"] as? String
        serviceName = service["name"] as? String ?? ""
        serviceVersion = service["version"] as? String ?? ""
        serviceBuild = service["build"] as? String ?? ""
        provenance = Provenance(object["provenance"])
        if let kept = object["previous"] as? [String: Any], let path = kept["path"] as? String {
            previous = Kept(path: path, version: kept["version"] as? String ?? "",
                            provenance: Provenance(kept["provenance"]))
        }
        verified = object["verified"] as? [String] ?? []
        copySource = object["copySource"] as? String
        feed = object["feed"] as? String ?? ""
    }
}

/// One build the distribution feed offers.
struct Release: Identifiable, Equatable {
    var version: String
    var build: String
    var published: Date?
    var bytes: Int
    var verified: Bool
    var id: String { version }

    var megabytes: String { "\(Int((Double(bytes) / 1_048_576).rounded())) MB" }

    init?(_ object: [String: Any]) {
        guard let version = object["version"] as? String else { return nil }
        self.version = version
        build = object["build"] as? String ?? ""
        published = (object["published"] as? Double).map { Date(timeIntervalSince1970: $0) }
        bytes = object["bytes"] as? Int ?? 0
        verified = object["verified"] as? Bool ?? false
    }
}

/// A runtime replacement that is running or has just ended.
struct RuntimeJob: Equatable {
    var title: String
    var lines: [String] = []
    /// 0...1 while a download reports how far it is; nil otherwise.
    var fraction: Double?
    var running = true
    var failed = false

    /// Take one line of the engine's stderr: `[fetch-vendor]   12.3%   76 MB  5.1 MB/s`.
    mutating func take(_ line: String) {
        let text = line.replacingOccurrences(of: "[fetch-vendor] ", with: "")
            .replacingOccurrences(of: "[codex-computer-use] ", with: "")
            .trimmingCharacters(in: .whitespaces)
        guard !text.isEmpty else { return }
        if let percent = Self.percent(text) {
            fraction = percent / 100
            if let last = lines.last, Self.percent(last) != nil { lines.removeLast() }
        } else if fraction != nil, !text.hasPrefix("downloading") {
            fraction = nil
        }
        lines.append(text)
        if lines.count > 200 { lines.removeFirst(lines.count - 200) }
    }

    static func percent(_ text: String) -> Double? {
        guard let sign = text.firstIndex(of: "%") else { return nil }
        let number = text[..<sign].trimmingCharacters(in: .whitespaces)
        return number.contains(" ") ? nil : Double(number)
    }
}

// MARK: the approval prompt

/// What the engine sends `CUAConsole --approve` on stdin.
struct PromptRequest {
    var kind = "app"          // app | read | write
    var name = ""
    var identifier = ""
    var path: String?
    var host = ""
    var warning: String?
    var risk: String?
    var timeout = 120
    var minutes = 30

    var isSite: Bool { kind != "app" }

    init() {}

    init?(json: Data) {
        guard let object = try? JSONSerialization.jsonObject(with: json) as? [String: Any],
              let kind = object["kind"] as? String, ["app", "read", "write"].contains(kind)
        else { return nil }
        self.kind = kind
        name = object["name"] as? String ?? ""
        identifier = object["id"] as? String ?? ""
        path = object["path"] as? String
        host = object["host"] as? String ?? ""
        warning = Self.words(object["warning"])
        risk = Self.words(object["risk"])
        timeout = min(max(object["timeout"] as? Int ?? timeout, 1), 600)
        minutes = min(max(object["minutes"] as? Int ?? minutes, 1), 1440)
        if isSite ? host.isEmpty : (name.isEmpty && identifier.isEmpty) { return nil }
    }

    private static func words(_ value: Any?) -> String? {
        switch value {
        case let text as String: return text.isEmpty ? nil : text
        case let number as NSNumber: return number.stringValue
        default: return nil
        }
    }

    /// "30 分钟" / "2 hours": whole hours when they divide evenly, as the engine says it.
    var duration: String {
        if minutes % 60 == 0 {
            let hours = minutes / 60
            return L("\(hours) 小时", hours == 1 ? "1 hour" : "\(hours) hours")
        }
        return L("\(minutes) 分钟", minutes == 1 ? "1 minute" : "\(minutes) minutes")
    }
}

/// What handing an app or a site over means, for the kinds where it is not obvious.
enum RiskHint {
    private static let groups: [(prefixes: [String], zh: String, en: String)] = [
        (["com.apple.terminal", "com.googlecode.iterm2", "dev.warp.", "com.mitchellh.ghostty",
          "net.kovidgoyal.kitty", "io.alacritty", "co.zeit.hyper"],
         "这是终端：放行后 AI 可以在里面运行任意命令。",
         "This is a terminal: once allowed, the agent can run any command in it."),
        (["com.1password.", "com.agilebits.", "com.bitwarden.", "com.apple.passwords",
          "com.apple.keychainaccess", "com.lastpass.", "com.dashlane."],
         "这是密码管理器：放行后 AI 能看到并操作里面保存的密码。",
         "This is a password manager: once allowed, the agent can see and use what it stores."),
        (["com.apple.systempreferences"],
         "这是系统设置：放行后 AI 可以修改系统和隐私设置。",
         "This is System Settings: once allowed, the agent can change system and privacy settings."),
        (["com.apple.safari", "com.google.chrome", "org.mozilla.firefox", "com.microsoft.edgemac",
          "company.thebrowser.", "com.brave.browser", "com.vivaldi.", "com.operasoftware."],
         "这是浏览器：放行后 AI 能操作你登录的所有网站，禁止名单里的除外。",
         "This is a browser: once allowed, the agent can act on every site you are signed in to, except those on the deny list."),
        (["com.apple.mail", "com.apple.mobilesms", "com.tencent.xinwechat", "com.tinyspeck.slackmacgap",
          "ru.keepcoder.telegram", "com.microsoft.outlook", "com.hnc.discord", "com.tencent.qq"],
         "这是通讯应用：放行后 AI 可以读你的消息，并以你的名义发送。",
         "This is a messaging app: once allowed, the agent can read your messages and send as you."),
        (["com.apple.finder"],
         "这是访达：放行后 AI 可以移动、改名和删除文件。",
         "This is Finder: once allowed, the agent can move, rename and delete files."),
    ]

    static func app(_ identifier: String) -> String? {
        let wanted = identifier.lowercased()
        for group in groups where group.prefixes.contains(where: wanted.hasPrefix) {
            return L(group.zh, group.en)
        }
        return nil
    }

    static func site(level: String) -> String? {
        level == "write"
            ? L("AI 会以你在这个网站上的登录身份点击和跳转。",
                "The agent clicks and navigates as whoever you are signed in as on this site.")
            : nil
    }
}

// MARK: HTTP transport

/// Read-only status of the HTTP LaunchAgent and token file, as `HTTP.status()`
/// reports it. Never reads or carries the token itself.
struct HTTPStatus: Equatable, Sendable {
    static let defaultURL = "http://127.0.0.1:\(HTTP.defaultPort)/mcp"
    static let defaultTokenFile = "~/.codex-computer-use/http-token"

    var installed = false
    var loaded = false
    var state: String?
    var pid: Int?
    var port = HTTP.defaultPort
    /// The address the listener is on: 127.0.0.1 unless the user moved it.
    var bind = HTTP.defaultBind
    var url = HTTPStatus.defaultURL
    var tokenFile = ""
    var tokenPresent = false

    init(installed: Bool = false, loaded: Bool = false, state: String? = nil, pid: Int? = nil,
         port: Int = HTTP.defaultPort, url: String = HTTPStatus.defaultURL,
         tokenFile: String = "", tokenPresent: Bool = false, bind: String = HTTP.defaultBind) {
        self.installed = installed
        self.loaded = loaded
        self.state = state
        self.pid = pid
        self.port = port
        self.bind = bind
        self.url = url
        self.tokenFile = tokenFile
        self.tokenPresent = tokenPresent
    }

    init(_ object: [String: Any]) {
        installed = object["installed"] as? Bool ?? false
        loaded = object["loaded"] as? Bool ?? false
        state = object["state"] as? String
        pid = object["pid"] as? Int
        port = object["port"] as? Int ?? HTTP.defaultPort
        bind = (object["bind"] as? String).flatMap(HTTP.parseBind) ?? HTTP.defaultBind
        url = object["url"] as? String ?? "http://127.0.0.1:\(port)/mcp"
        tokenFile = object["tokenFile"] as? String ?? ""
        tokenPresent = object["tokenPresent"] as? Bool ?? false
    }

    /// True when machines other than this one can reach the listener.
    var exposed: Bool { !HTTP.isLoopback(bind) }

    /// What is wrong with a token the user typed, or nil: the engine's rule, in the
    /// user's language, and never with the token in it.
    static func tokenProblem(_ text: String) -> String? {
        let bytes = Array(text.utf8)
        guard HTTP.tokenProblem(bytes) != nil else { return nil }
        let lengths = HTTP.tokenLengths
        if !lengths.contains(bytes.count) {
            return L("要 \(lengths.lowerBound) 到 \(lengths.upperBound) 个字符，现在是 \(bytes.count) 个。",
                     "It must be \(lengths.lowerBound) to \(lengths.upperBound) characters; this is \(bytes.count).")
        }
        return L("只能用字母、数字和 - . _ ~ + /（= 只能在末尾）。",
                 "Letters, digits and - . _ ~ + / only (= at the end at most).")
    }

    /// What is wrong with an address the user typed, or nil.
    static func bindProblem(_ text: String) -> String? {
        HTTP.parseBind(text) == nil
            ? L("要填本机的一个 IPv4 地址，如 127.0.0.1；0.0.0.0 表示全部。",
                "An IPv4 address of this Mac, such as 127.0.0.1; 0.0.0.0 is all of them.")
            : nil
    }

    /// One-line `claude mcp add` command for MCP over HTTP. The shell reads the token
    /// file when the user runs the command; the token itself never appears here.
    static func command(url: String, tokenFile: String) -> String {
        "claude mcp add --transport http --scope user codex-computer-use \(Engine.quoted(url)) "
            + "--header \"Authorization: Bearer $(cat \(Engine.quoted(tokenFile)))\""
    }

    /// That command for the listener as it is, or as it would be when turned on.
    static func command(for status: HTTPStatus?) -> String {
        let url = status.map(\.url).flatMap { $0.isEmpty ? nil : $0 } ?? defaultURL
        let file = status.map(\.tokenFile).flatMap { $0.isEmpty ? nil : $0 } ?? defaultTokenFile
        return command(url: url, tokenFile: file)
    }
}

// MARK: system permissions

/// Whether the service has Accessibility and Screen Recording, as far as the log
/// tells. The service does not answer the question, so this is read off its last
/// call: an inference, and only as fresh as that call. A call that went through
/// shows that the service was not turned away, not which of the two it used.
enum ServiceAccess: Equatable {
    case unknown
    case granted(Date?)
    case denied(Date?)

    /// What the service says when it lacks them.
    static let refusals = ["-10009", "permissions are not granted"]
    /// A failure to find the app repeats the caller's own words: never taken as the
    /// service's.
    static let unresolved = "could not resolve app"

    /// `records` newest first. What counts, whichever is newest:
    /// - a call refused for want of the permissions (not a browser tool's);
    /// - an action the service carried out (`focus_app` is this Mac's `open`);
    /// - an app let through with no refusal after it: a read that worked leaves
    ///   nothing else. While that call is still under way this is early; a refusal,
    ///   if one comes, is newer and takes over.
    static func read(_ records: [AuditRecord]) -> ServiceAccess {
        for (index, record) in records.enumerated() {
            switch record.event {
            case "refused":
                let reason = record.detail.lowercased()
                if !record.tool.hasPrefix("browser_"), !reason.contains(unresolved),
                   refusals.contains(where: reason.contains) {
                    return .denied(record.time)
                }
            case "action":
                if record.tool != "focus_app" { return .granted(record.time) }
            case "app_authorised":
                guard index > 0 else { return .granted(record.time) }
                let next = records[index - 1]
                if next.event != "refused", !(next.event == "action" && next.tool == "focus_app") {
                    return .granted(record.time)
                }
            default:
                break
            }
        }
        return .unknown
    }

    var word: String {
        switch self {
        case .unknown: return L("未知", "Unknown")
        case .granted: return L("可用", "Working")
        case .denied: return L("未授权", "Not granted")
        }
    }

    /// One line on where the word comes from. `logging` is whether the log is kept.
    func note(logging: Bool) -> String {
        switch self {
        case .unknown:
            return logging
                ? L("服务不让查，调用过一次应用后才知道。", "The service does not say; one call on an app will tell.")
                : L("日志关着，看不出来。", "The log is off, so there is nothing to go by.")
        case .granted(let time):
            return L("最近一次调用没被拒\(Self.at(time))。", "The last call was not turned away\(Self.at(time)).")
        case .denied(let time):
            return L("最近一次调用因缺系统权限被拒\(Self.at(time))。已经给了还这样，就重装启动代理。",
                     "The last call was refused for want of them\(Self.at(time)). If they are given, reinstall the launch agent.")
        }
    }

    private static func at(_ time: Date?) -> String {
        guard let time else { return "" }
        let today = Calendar.current.isDateInToday(time)
        return L("，", ", ") + time.formatted(date: today ? .omitted : .abbreviated, time: .shortened)
    }
}
