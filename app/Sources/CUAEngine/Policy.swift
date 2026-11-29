import Foundation

/// What Computer Use may touch, as the policy file states it with the defaults
/// filled in and the values checked.
public struct Policy {
    public var mode = "allowlist"
    public var allow: [String] = []
    public var deny: [String] = []
    public var screenDeny: [String] = []
    /// "ask" mode asks in a dialog on screen; an unanswered one refuses after
    /// `timeout` seconds. A plain yes lasts `temporaryMinutes`.
    public var approvalsPersist = true
    public var approvalsTimeout = 120
    public var temporaryMinutes = 30
    public var auditEnabled = true
    public var auditPath: String?
    public var screenshots = "image"
    /// The CLI writes each screenshot to <state>/screenshots; only the newest this
    /// many stay there. 0 keeps every one.
    public var screenshotsKeep = 50
    /// Sites, by host: "read" for page text, "write" for clicking and navigating
    /// (write implies read); "deny" always wins.
    public var browserRead: [String] = []
    public var browserWrite: [String] = []
    public var browserDeny: [String] = []
    /// What was approved in this process and is not on a list: "accepted" for good, or
    /// {"until": epoch}. Never read from a file, and gone with the process.
    var sessionApprovals: [String: Any] = [:]

    public init() {}

    /// The policy in force: the file's, or the defaults when there is no file. A file
    /// that cannot be read or holds something the engine refuses to start on is
    /// fatal: a malformed policy must not silently open anything up.
    public static func load() throws -> Policy {
        let path = Config.policyPath()
        guard Config.isFile(path) else { return try from(nil) }
        guard let data = Files.read(path), let stored = JSON.parse(data) else {
            throw EngineError.fatal("codex-computer-use: cannot read policy \(path): it is not valid JSON")
        }
        return try from(stored)
    }

    /// The policy a stored object stands for.
    public static func from(_ stored: Any?) throws -> Policy {
        var policy = Policy()
        let user = stored as? [String: Any] ?? [:]

        let mode = PythonText.lower(text(user["mode"] ?? "allowlist"))
        guard ["allowlist", "ask", "open"].contains(where: { PythonText.equals(mode, $0) }) else {
            throw EngineError.fatal("codex-computer-use: policy.mode must be allowlist|ask|open, got '\(mode)'")
        }
        policy.mode = mode
        policy.allow = names(user["allow"])
        policy.deny = names(user["deny"])
        policy.screenDeny = names(user["screen_deny"])

        let screenshots = PythonText.lower(text(user["screenshots"] ?? "image"))
        policy.screenshots = ["image", "text", "both", "off"].contains(where: { PythonText.equals(screenshots, $0) })
            ? screenshots : "image"

        if let keep = user["screenshots_keep"] {
            guard case .int(let count) = JSON.kind(keep), count >= 0 else {
                throw EngineError.fatal("codex-computer-use: policy.screenshots_keep must be a whole "
                    + "number of screenshots to keep (0 keeps all), got \(JSON.dumps(keep))")
            }
            policy.screenshotsKeep = Int(count)
        }

        if let browser = user["browser"] {
            guard let rules = browser as? [String: Any] else {
                throw EngineError.fatal("codex-computer-use: policy.browser must be an object with "
                    + "read/write/deny lists")
            }
            policy.browserRead = try hosts(rules, "read")
            policy.browserWrite = try hosts(rules, "write")
            policy.browserDeny = try hosts(rules, "deny")
        }

        if let approvals = user["approvals"] {
            guard let rules = approvals as? [String: Any] else {
                throw EngineError.fatal("codex-computer-use: policy.approvals must be an object")
            }
            if let persist = rules["persist"] {
                guard case .bool(let flag) = JSON.kind(persist) else {
                    throw EngineError.fatal("codex-computer-use: policy.approvals.persist must be a boolean")
                }
                policy.approvalsPersist = flag
            }
            policy.approvalsTimeout = try bounded(rules, "timeout", 120, 10, 600)
            policy.temporaryMinutes = try bounded(rules, "temporary_minutes", 30, 1, 1440)
        }

        if let audit = user["audit"] {
            guard let rules = audit as? [String: Any] else {
                throw EngineError.fatal("codex-computer-use: policy.audit must be an object")
            }
            if let enabled = rules["enabled"] {
                guard case .bool(let flag) = JSON.kind(enabled) else {
                    throw EngineError.fatal("codex-computer-use: policy.audit.enabled must be a boolean")
                }
                policy.auditEnabled = flag
            }
            if let path = rules["path"], !(path is NSNull) {
                guard case .string(let text) = JSON.kind(path) else {
                    throw EngineError.fatal("codex-computer-use: policy.audit.path must be a string")
                }
                policy.auditPath = text.isEmpty ? nil : text
            }
        }
        return policy
    }

    private static func text(_ value: Any) -> String {
        if case .string(let held) = JSON.kind(value) { return held }
        return JSON.dumps(value)
    }

    /// A list of app names: anything that is not a list counts as empty.
    private static func names(_ value: Any?) -> [String] {
        (value as? [Any] ?? []).map(text)
    }

    private static func hosts(_ rules: [String: Any], _ name: String) throws -> [String] {
        guard let held = rules[name] else { return [] }
        guard let entries = held as? [Any] else {
            throw EngineError.fatal("codex-computer-use: policy.browser.\(name) must be a list of host names")
        }
        var seen = Set<String>(), out: [String] = []
        for entry in entries {
            guard let pattern = hostPattern(entry) else {
                throw EngineError.fatal("codex-computer-use: policy.browser.\(name) must contain host "
                    + "patterns or http(s) URLs, got \(PythonText.repr(entry))")
            }
            if !pattern.isEmpty, seen.insert(pattern).inserted { out.append(pattern) }
        }
        return out
    }

    /// Normalise one browser list entry: "" when blank, nil when refused.
    static func hostPattern(_ entry: Any?) -> String? {
        guard case .string(let raw) = JSON.kind(entry) else { return nil }
        let text = PythonText.strip(raw)
        if text.isEmpty { return "" }
        if PythonText.contains(text, "://") {
            let host = Authorization.urlHost(text)
            return !host.isEmpty && !host.unicodeScalars.contains("*") ? host : nil
        }
        if PythonText.equals(text, "*") { return "*" }
        let wildcard = PythonText.hasPrefix(text, "*.")
        var body = wildcard ? String(text.unicodeScalars.dropFirst(2)) : text
        if body.unicodeScalars.contains("*") { return nil }
        if wildcard {
            if body.unicodeScalars.first == "." { return nil }
        } else if !body.unicodeScalars.contains(":") {
            body = String(body.unicodeScalars.drop { $0 == "." })
            if body.isEmpty { return nil }
        }
        let host = body.unicodeScalars.contains(":") ? Authorization.canonicalIPv6(body) : Authorization.plainHost(body)
        guard !host.isEmpty else { return nil }
        return wildcard ? "*." + host : host
    }

    private static func bounded(_ section: [String: Any], _ key: String, _ fallback: Int,
                                _ low: Int, _ high: Int) throws -> Int {
        guard case .int(let held) = JSON.kind(section[key] ?? fallback) else {
            throw EngineError.fatal("codex-computer-use: policy.approvals.\(key) must be a whole number")
        }
        return min(max(Int(clamping: held), low), high)
    }
}

/// An app as the service knows it.
public struct Target {
    public var bundleID: String
    public var displayName: String
    public var appPath: String?
    public var risk: Any?
    public var warning: String?
}

/// Temporary approvals on file: `{key: {"until": epoch}}`.
enum Approvals {
    static func load() -> [String: [String: Any]] {
        guard let data = Files.read(Config.approvalsPath()), let held = JSON.parse(data) as? [String: Any]
        else { return [:] }
        return held.compactMapValues { $0 as? [String: Any] }
    }

    /// An approval in force: {"until": epoch} until that moment; "accepted", which is
    /// only ever held in memory, for as long as the process.
    static func inForce(_ value: Any?) -> Bool {
        if value as? String == "accepted" { return true }
        return active(value as? [String: Any])
    }

    static func active(_ value: [String: Any]?) -> Bool {
        guard let until = value?["until"] else { return false }
        switch JSON.kind(until) {
        case .int(let moment): return Double(moment) > Date().timeIntervalSince1970
        case .double(let moment): return moment > Date().timeIntervalSince1970
        case .string(let moment): return (Double(moment) ?? 0) > Date().timeIntervalSince1970
        default: return false
        }
    }
}

/// The lock an engine holds while its approval dialog is on screen. Per user and
/// independent of the state directory, so every engine process sees it, whichever
/// language it is written in.
enum ApprovalLock {
    static var path = Config.home + "/Library/Caches/codex-computer-use/approval.lock"

    /// True while another live process is showing an approval dialog.
    static func pending() -> Bool {
        guard let data = Files.read(path), let lock = JSON.parse(data) as? [String: Any],
              let pid = (lock["pid"] as? NSNumber)?.int32Value,
              let until = (lock["until"] as? NSNumber)?.doubleValue else { return false }
        if pid == ProcessInfo.processInfo.processIdentifier || Date().timeIntervalSince1970 > until { return false }
        // Alive, or alive and someone else's: both mean a dialog may be up.
        return kill(pid, 0) == 0 || errno != ESRCH
    }
}

/// The log of what was done and what was refused. Typed text is never in it, only
/// what the callers put in a record; this only stamps and appends.
enum Audit {
    /// Past this size the log moves to `<path>.1`, replacing the previous one.
    static let maxBytes = 1024 * 1024

    static func path(_ policy: Policy) -> String {
        policy.auditPath ?? Config.join(Config.stateDir(), "audit.jsonl")
    }

    static func write(_ policy: Policy, _ record: [String: Any]) {
        guard policy.auditEnabled else { return }
        var stamped = record
        stamped["ts"] = Files.stamp("yyyy-MM-dd'T'HH:mm:ss'Z'", utc: true)
        let path = self.path(policy)
        Files.rollOver(path, limit: maxBytes)
        _ = Files.append(JSON.dumps(stamped) + "\n", to: path)
    }
}

/// The local half of the decision. The order, for every call that names an app:
///
///   1. the service's own policy: "forbidden" / "denied" is final
///      (and so are the console app, where this policy is edited, and the apps the
///      agent runs in: `Hosts`)
///   2. the local deny list: final
///   3. the local allow list, or a temporary approval still in force: allowed
///   4. mode "open": allowed
///   5. mode "ask": the user is asked in a dialog on screen
///   6. mode "allowlist" (the default): refused, with what to add where
enum Authorization {
    static let policyRequest = "ComputerUseIPCAppPolicyRequest"

    /// Ask the service about an app: identity, path, risk, and its own decision.
    static func resolveTarget(_ app: String, timeout: TimeInterval = 60,
                              through request: Service.Transport) throws -> Target {
        let reply = try request(policyRequest, ["app": app], timeout)
        guard JSON.truthy(reply["ok"]) else {
            let why = (reply["error"] as? String) ?? JSON.dumps(reply)
            // A fault, not a decision: the app is not there, or the service is not.
            throw EngineError.runtime("Computer Use service could not resolve app '\(app)': \(why)")
        }
        guard let result = reply["result"] as? [String: Any], let found = result["target"] as? [String: Any] else {
            throw EngineError.denied("Computer Use service returned no target for app '\(app)'")
        }
        let bundle = found["bundleIdentifier"] as? String
        let decision = PythonText.lower((result["decision"] as? String) ?? "")
        if PythonText.equals(decision, "denied") {
            throw EngineError.denied("Computer Use is blocked from using '\(bundle ?? "")' by your organization's policy.")
        }
        if PythonText.equals(decision, "forbidden") {
            throw EngineError.denied("Computer Use is not allowed to use '\(bundle ?? "")' for safety reasons.")
        }
        let name = (found["displayName"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? app
        return Target(bundleID: bundle ?? "", displayName: name,
                      appPath: (found["appPath"] as? String).flatMap { $0.isEmpty ? nil : $0 },
                      risk: found["risk"], warning: found["warningSubtitle"] as? String)
    }

    static func matches(_ entries: [String], _ target: Target, _ app: String) -> Bool {
        let keys: Set<[Unicode.Scalar]> = [
            Array(PythonText.lower(target.bundleID).unicodeScalars),
            Array(PythonText.lower(target.displayName).unicodeScalars),
            Array(PythonText.lower(app).unicodeScalars),
        ]
        return entries.contains { keys.contains(Array(PythonText.lower($0).unicodeScalars)) }
    }

    /// The identifier to hand to the service, or `.denied` with the reason. In "ask"
    /// mode this is where the user is asked, and where the answer is kept.
    static func authorize(_ policy: inout Policy, _ target: Target, _ app: String, hosts: [HostApp]?) throws -> String {
        // Nothing runs while an approval dialog is open, so nothing can click it.
        if ApprovalLock.pending() {
            throw EngineError.denied("An approval dialog is waiting for the user; nothing runs until it is "
                + "answered. Wait for the user instead of retrying.")
        }
        let bundle = target.bundleID.isEmpty ? app : target.bundleID
        let grant = target.appPath ?? bundle
        if [bundle, app].contains(where: { PythonText.equals(PythonText.lower($0), Config.consoleBundleID) }) {
            throw EngineError.denied("\(target.displayName) is where the user edits what Computer Use may do, "
                + "so Computer Use never drives it. No policy or approval changes that.")
        }
        // Nor the app the agent runs in, where its own permission prompts are shown:
        // an agent that could click those would be approving itself. `hosts` is nil
        // when nobody could tell where the call comes from, and then any app may be it.
        if let objection = Hosts.objection(to: target, typed: app, hosts: hosts) {
            throw EngineError.denied(objection.message)
        }
        if matches(policy.deny, target, app) {
            throw EngineError.denied("\(target.displayName) is on the local deny list (\(Config.policyPath())).")
        }
        let preapproved = matches(policy.allow, target, app) || (!bundle.isEmpty && remembered(policy, bundle))
        if preapproved || policy.mode == "open" { return grant }
        if policy.mode == "ask" {
            let subject: [String: Any] = [
                "kind": "app", "name": target.displayName, "id": bundle, "path": target.appPath ?? NSNull(),
                "warning": target.warning ?? NSNull(), "risk": target.risk ?? NSNull(),
            ]
            try ask(&policy, subject, what: "use \(target.displayName)", key: bundle)
            return grant
        }
        throw EngineError.denied("Computer Use is in allowlist mode and \(target.displayName) (\(bundle)) is "
            + "not allowed.\n  Add '\(bundle)' to \"allow\" in \(Config.policyPath()), or switch \"mode\" to "
            + "\"ask\" to be asked each time.")
    }

    /// Approved for good or for a while that has not run out, here or in approvals.json.
    static func remembered(_ policy: Policy, _ key: String) -> Bool {
        Approvals.inForce(policy.sessionApprovals[key]) || Approvals.active(Approvals.load()[key])
    }

    /// Ask the user. "Allow for N" holds until it runs out; "always" puts the app or
    /// the site on the list it belongs to, as if the user had written it there.
    ///
    /// A temporary answer is kept in memory and, unless `persist` is off, in
    /// approvals.json, so every later process (each one-off call is one) honours it
    /// too. An "always" that cannot be written on a list (`persist` is off, or the
    /// policy file cannot be changed) lasts as long as this process.
    static func ask(_ policy: inout Policy, _ subject: [String: Any], what: String, key: String) throws {
        let answer = Dialog.ask(subject, timeout: policy.approvalsTimeout, minutes: policy.temporaryMinutes)
        Audit.write(policy, ["event": "approval", "target": key, "answer": answer.rawValue])
        switch answer {
        case .always:
            if !(policy.approvalsPersist && allowForGood(&policy, key)) { policy.sessionApprovals[key] = "accepted" }
        case .temporary:
            let grant: [String: Any] = ["until": Int(Date().timeIntervalSince1970) + policy.temporaryMinutes * 60]
            policy.sessionApprovals[key] = grant
            if policy.approvalsPersist { try? Approvals.save(key, grant) }
        case .timeout:
            throw EngineError.denied("Nobody answered the approval dialog within \(policy.approvalsTimeout)s, "
                + "so Computer Use may not \(what).")
        case .unavailable:
            throw EngineError.denied("Computer Use could not show an approval dialog here, so it may not "
                + "\(what). Add it to the allow lists in \(Config.policyPath()) instead.")
        case .deny:
            throw EngineError.denied("The user did not approve Computer Use to \(what).")
        }
    }

    /// (section, list, entry) on the policy's lists for what an approval key names.
    static func list(for key: String) -> (section: String?, name: String, entry: String)? {
        guard PythonText.hasPrefix(key, "browser:") else { return (nil, "allow", key) }
        let rest = Array(key.unicodeScalars.dropFirst("browser:".unicodeScalars.count))
        guard let colon = rest.firstIndex(of: ":") else { return nil }
        let level = String(String.UnicodeScalarView(rest[..<colon]))
        let hostScalars = rest[(colon + 1)...]
        guard ["read", "write"].contains(where: { PythonText.equals(level, $0) }),
              !hostScalars.isEmpty, !hostScalars.contains("*") else { return nil }
        return ("browser", level, String(String.UnicodeScalarView(hostScalars)))
    }

    /// Put what the user always allows on its list in the policy file: `allow` for an
    /// app, `browser.read` or `browser.write` for a site. False when the file cannot
    /// be changed; the answer then holds for this process only.
    static func allowForGood(_ policy: inout Policy, _ key: String) -> Bool {
        guard let place = list(for: key),
              (try? PolicyFile.add(place.entry, to: place.name, section: place.section)) != nil else { return false }
        Audit.write(policy, ["event": "allow_listed", "target": key,
                             "list": place.section.map { "\($0).\(place.name)" } ?? place.name])
        // This process goes by the policy it holds, so the entry goes in there as well.
        func put(_ entries: inout [String]) {
            let lowered = PythonText.lower(place.entry)
            if !entries.contains(where: { PythonText.equals(PythonText.lower($0), lowered) }) {
                entries.append(place.entry)
            }
        }
        switch (place.section, place.name) {
        case (nil, _): put(&policy.allow)
        case (_, "read"): put(&policy.browserRead)
        default: put(&policy.browserWrite)
        }
        return true
    }

    /// Of the hosts a browser window is showing, the ones on the browser deny list.
    /// `hosts` is what the service reports with an app's state (`observedHostnames`):
    /// the page in the front tab and every frame in it.
    static func deniedHosts(_ policy: Policy, _ hosts: Any?) -> [String] {
        guard !policy.browserDeny.isEmpty, let shown = hosts as? [Any] else { return [] }
        let seen = Set(shown.compactMap { $0 as? String }.map { host -> [Unicode.Scalar] in
            var scalars = Array(PythonText.lower(PythonText.strip(host)).unicodeScalars)
            if scalars.count >= 2, scalars.first == "[", scalars.last == "]" {
                scalars = Array(scalars.dropFirst().dropLast())
            }
            while scalars.last == "." { scalars.removeLast() }
            return scalars
        })
        return seen.map { String(String.UnicodeScalarView($0)) }
            .filter { hostMatches(policy.browserDeny, $0) }
            .sorted(by: PosixPath.precedes)
    }

    /// A pattern covers the host and its subdomains; `*` covers every site.
    static func hostMatches(_ patterns: [String], _ host: String) -> Bool {
        guard !host.isEmpty else { return false }
        return patterns.contains { pattern in
            if PythonText.equals(pattern, "*") { return true }
            let base = PythonText.hasPrefix(pattern, "*.") ? String(pattern.unicodeScalars.dropFirst(2)) : pattern
            return PythonText.equals(host, base) || PythonText.hasSuffix(host, "." + base)
        }
    }

    static func screenshotMode(_ policy: Policy, _ target: Target) -> String {
        matches(policy.screenDeny, target, target.bundleID) ? "off" : policy.screenshots
    }
}
