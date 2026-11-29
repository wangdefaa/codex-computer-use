import Foundation

/// `--manage`: what the console app asks for. It shows and edits the state files but
/// never writes one itself: every change comes through here, so it is checked by the
/// code that will later read it.
///
/// Every operation answers a JSON object. Nothing here prints, so the console app can
/// call it in its own process; `cua --manage OP` prints the answer.
public enum Manage {
    /// Every operation the Python engine has, in its order.
    public static let operations = ["paths", "status", "policy-get", "policy-set", "approvals", "approval-revoke",
                                    "vendor", "vendor-feed"]
    /// The ones that read a JSON object from their input (stdin on the command line).
    static let readingInput: Set<String> = ["policy-set", "approval-revoke"]

    typealias Handler = (Data?) throws -> [String: Any]

    static let handlers: [String: Handler] = [
        "paths": { _ in paths() },
        "status": { _ in status() },
        "policy-get": { _ in policyGet() },
        "policy-set": { input in try policySet(input) },
        "approvals": { _ in approvals() },
        "approval-revoke": { input in try approvalRevoke(input) },
        "vendor": { _ in Vendor.manageReport() },
        "vendor-feed": { _ in try Vendor.manageFeed() },
    ]

    /// (0, the answer), (1, {"ok": false, "error"}) when it failed or was refused, or
    /// (2, {"ok": false, "error"}) for something that is not an operation.
    /// `input` is what a reading operation reads; nil is no input at all.
    public static func run(_ operation: String, input: Data?) -> (status: Int32, answer: [String: Any]) {
        guard let handler = handlers[operation] else {
            return (2, ["ok": false, "error": "unknown operation \(Py.repr(operation))"])
        }
        do {
            return (0, try handler(input))
        } catch let failure as Py.Failure {
            return (1, ["ok": false, "error": failure.message])
        } catch {
            return (1, ["ok": false, "error": (error as? EngineError)?.message ?? error.localizedDescription])
        }
    }

    /// The JSON text `cua --manage` prints for an answer.
    public static func json(_ answer: [String: Any], status: Int32 = 0) -> String {
        status == 0 ? JSON.dumps(answer, indent: 2) : JSON.dumps(answer)
    }

    /// The JSON object a reading operation was given.
    static func input(_ data: Data?) throws -> OrderedJSON {
        let raw = try data.map { try Py.decodeUTF8($0, escaping: true) } ?? ""
        let wrong = Py.Failure(message: "this operation reads a JSON object from stdin")
        if raw.unicodeScalars.allSatisfy(Py.space) { throw wrong }
        let value = try Py.loads(raw)
        guard case .object = value else { throw wrong }
        return value
    }

    // MARK: the operations

    static func paths() -> [String: Any] {
        let (shaped, _) = ManagedPolicy.usable()
        let audit = shaped.auditPath()
        let state = Config.stateDir()
        return [
            "version": Config.version, "consoleBundleId": Config.consoleBundleID, "state": state,
            "policy": Config.policyPath(), "approvals": Config.approvalsPath(), "audit": audit,
            "screenshots": Config.join(state, "screenshots"),
            "logs": ["daemon": Config.join(state, Daemon.logName), "service": Config.join(state, "service.log"),
                     "shim": Config.join(state, "appserver-shim.log")],
        ]
    }

    /// computer_use_status without the probe: it reports, and starts nothing.
    static func status() -> [String: Any] {
        let (shaped, error) = ManagedPolicy.usable()
        var info = Service.environmentReport(shaped.policy)
        info["policyError"] = error ?? NSNull()
        return info
    }

    static func policyGet() -> [String: Any] {
        let path = Config.policyPath()
        var (stored, error) = ManagedPolicy.stored()
        var policy: Any = NSNull()
        if error == nil, let stored {
            do { policy = try ManagedPolicy.shaped(stored).plain } catch let refused { error = message(refused) }
        }
        return ["path": path, "exists": Config.isFile(path), "stored": stored?.plain ?? NSNull(),
                "policy": policy, "error": error ?? NSNull(), "defaults": ManagedPolicy.defaults.plain]
    }

    static func policySet(_ data: Data?) throws -> [String: Any] {
        let shaped = try ManagedPolicy.write(try input(data))
        let policy = shaped.policy
        Audit.write(policy, ["event": "policy_written", "mode": policy.mode, "allow": policy.allow.count,
                             "deny": policy.deny.count,
                             "browser": ["read": policy.browserRead.count, "write": policy.browserWrite.count,
                                         "deny": policy.browserDeny.count]])
        return ["ok": true, "policy": shaped.plain]
    }

    static func approvals() -> [String: Any] {
        let listed: [[String: Any]] = ManagedApprovals.load().sorted { Py.before($0.key, $1.key) }.map { key, grant in
            var level = "", host = ""
            if PythonText.hasPrefix(key, "browser:") {
                let rest = Array(key.unicodeScalars.dropFirst("browser:".unicodeScalars.count))
                if let colon = rest.firstIndex(of: ":") {
                    level = String(String.UnicodeScalarView(rest[..<colon]))
                    host = String(String.UnicodeScalarView(rest[(colon + 1)...]))
                } else {
                    level = String(String.UnicodeScalarView(rest))
                }
            }
            return ["key": key, "kind": host.isEmpty ? "app" : "browser", "target": host.isEmpty ? key : host,
                    "level": level.isEmpty ? NSNull() : level, "always": false,
                    "until": grant["until"]?.plain ?? NSNull(), "active": ManagedApprovals.active(grant)]
        }
        return ["path": Config.approvalsPath(), "approvals": listed]
    }

    static func approvalRevoke(_ data: Data?) throws -> [String: Any] {
        let asked = try input(data)
        // Only `"all": true` revokes everything; otherwise `keys` must be a list of strings.
        let keys: [String]?
        if case .bool(true)? = asked["all"] {
            keys = nil
        } else {
            guard case .array(let items)? = asked["keys"] else { throw revokeShape }
            keys = try items.map { item in
                guard case .string(let key) = item else { throw revokeShape }
                return key
            }
        }
        let gone = try ManagedApprovals.remove(keys)
        let (shaped, _) = ManagedPolicy.usable()
        for key in gone {
            Audit.write(shaped.policy, ["event": "approval_revoked", "target": key])
        }
        return ["ok": true, "removed": gone]
    }

    static let revokeShape = Py.Failure(message: #"pass {"keys": [...]} or {"all": true}"#)

    static func message(_ error: Error) -> String {
        (error as? Py.Failure)?.message ?? (error as? EngineError)?.message ?? error.localizedDescription
    }
}

/// The policy file as `--manage` shows it: the policy the Python engine makes of it,
/// every key it holds included, with refusals in the Python engine's words.
struct ManagedPolicy {
    /// The policy as the Python engine's `policy_from` gives it.
    var plain: [String: Any]
    /// The same, as this engine goes by it.
    var policy: Policy
    /// The `audit` setting as it was written, for what the Python engine does with it.
    var audit: OrderedJSON

    static let modes = ["allowlist", "ask", "open"]
    static let screenshotModes = ["image", "text", "both", "off"]

    static var defaults: ManagedPolicy {
        // The defaults are always a policy.
        (try? shaped(nil)) ?? ManagedPolicy(plain: [:], policy: Policy(), audit: .null)
    }

    /// `config.policy_from`: the defaults with what is stored over them, checked.
    /// Throws `.fatal`, with the reason, for one the engine refuses to start on.
    static func shaped(_ stored: OrderedJSON?) throws -> ManagedPolicy {
        var pairs: [(key: String, value: OrderedJSON)] = []
        if case .object(let held) = stored { pairs = held }
        func held(_ key: String) -> OrderedJSON? { pairs.first { $0.key == key }?.value }

        // Checked here first for the Python engine's words; `Policy.from` would refuse the same.
        let mode = PythonText.lower(Py.str(held("mode") ?? .string("allowlist")))
        guard modes.contains(where: { PythonText.equals(mode, $0) }) else {
            throw EngineError.fatal("codex-computer-use: policy.mode must be allowlist|ask|open, got \(Py.repr(mode))")
        }
        if let keep = held("screenshots_keep") {
            guard case .number(let written) = keep, Py.typeName(keep) == "int", written.unicodeScalars.first != "-" else {
                throw EngineError.fatal("codex-computer-use: policy.screenshots_keep must be a whole number of "
                    + "screenshots to keep (0 keeps all), got \(Py.repr(keep))")
            }
        }
        if let browser = held("browser"), case .object = browser {
            for name in ["read", "write", "deny"] {
                if let list = browser[name], case .array(let items) = list {
                    for item in items {
                        if case .string(let text) = item, Policy.hostPattern(text) != nil { continue }
                        throw EngineError.fatal("codex-computer-use: policy.browser.\(name) must contain host "
                            + "patterns or http(s) URLs, got \(Py.repr(item))")
                    }
                }
            }
        }
        let user = OrderedJSON.object(pairs).plain as? [String: Any] ?? [:]
        let policy = try Policy.from(user)

        var audit: OrderedJSON = .object([("enabled", .bool(true)), ("path", .null)])
        var approvals: OrderedJSON = .object([("persist", .bool(true)), ("timeout", .number("120")),
                                              ("temporary_minutes", .number("30"))])
        var out: [String: Any] = [:]
        for (key, value) in pairs {
            if key == "audit" || key == "approvals", case .object(let inner) = value {
                for pair in inner {
                    if key == "audit" { audit.set(pair.key, pair.value) } else { approvals.set(pair.key, pair.value) }
                }
            } else {
                out[key] = value.plain
            }
        }
        out["mode"] = mode
        for key in ["allow", "deny", "screen_deny"] {
            var names: [String] = []
            if let value = held(key), Py.truthy(value), case .array(let items) = value { names = items.map(Py.str) }
            out[key] = names
        }
        let screenshots = PythonText.lower(Py.str(held("screenshots") ?? .string("image")))
        out["screenshots"] = screenshotModes.contains { PythonText.equals(screenshots, $0) } ? screenshots : "image"
        out["screenshots_keep"] = held("screenshots_keep")?.plain ?? 50
        out["browser"] = ["read": policy.browserRead, "write": policy.browserWrite, "deny": policy.browserDeny]
        // A `prompt` an earlier version wrote is dropped: the question is always asked on screen.
        var rules = (approvals.plain as? [String: Any]) ?? [:]
        rules["prompt"] = nil
        rules["persist"] = policy.approvalsPersist
        rules["timeout"] = policy.approvalsTimeout
        rules["temporary_minutes"] = policy.temporaryMinutes
        out["approvals"] = rules
        out["audit"] = audit.plain
        return ManagedPolicy(plain: out, policy: policy, audit: audit)
    }

    /// `config.load_policy`, as `--manage` uses it: (the policy in force, nil), or
    /// (the defaults, why the file cannot be used).
    static func usable() -> (ManagedPolicy, String?) {
        let path = Config.policyPath()
        var user: OrderedJSON?
        if Config.isFile(path) {
            do {
                user = try Py.load(path)
            } catch {
                return (defaults, "codex-computer-use: cannot read policy \(path): \(Manage.message(error))")
            }
        }
        do {
            return (try shaped(user), nil)
        } catch {
            return (defaults, Manage.message(error))
        }
    }

    /// `config.stored_policy`: (what the policy file holds, nil), or (nil, why it
    /// cannot be read). No file is an empty object: the defaults apply.
    static func stored() -> (OrderedJSON?, String?) {
        let path = Config.policyPath()
        guard Config.isFile(path) else { return (.object([]), nil) }
        let held: OrderedJSON
        do { held = try Py.load(path) } catch { return (nil, "cannot read policy \(path): \(Manage.message(error))") }
        guard case .object = held else { return (nil, "policy \(path) does not hold a JSON object") }
        return (held, nil)
    }

    /// `config.write_policy`: check a policy object, then put it in the policy file in
    /// one step. Throws `.fatal`, leaving the file alone, for an object the engine
    /// would refuse to start on, and for a list or setting of the wrong kind, which it
    /// would quietly read as empty or as the default; a failure to write, in the words
    /// of the Python engine's OSError.
    static func write(_ stored: OrderedJSON) throws -> ManagedPolicy {
        guard case .object = stored else { throw EngineError.fatal("codex-computer-use: a policy is a JSON object") }
        for key in ["allow", "deny", "screen_deny"] {
            guard case .array(let items) = stored[key] ?? .array([]), items.allSatisfy({
                if case .string = $0 { return true } else { return false }
            }) else {
                throw EngineError.fatal("codex-computer-use: policy.\(key) must be a list of app names "
                    + "or bundle identifiers")
            }
        }
        if let screenshots = stored["screenshots"] {
            guard case .string(let mode) = screenshots, screenshotModes.contains(mode) else {
                throw EngineError.fatal("codex-computer-use: policy.screenshots must be image|text|both|off, "
                    + "got \(Py.repr(screenshots))")
            }
        }
        for key in ["audit", "approvals"] {
            if let value = stored[key], case .object = value { continue }
            if stored[key] != nil { throw EngineError.fatal("codex-computer-use: policy.\(key) must be an object") }
        }
        let shaped = try shaped(stored)
        // The settings in the order the defaults list them, then whatever else it holds.
        let (text, _) = try PolicyFile.text(of: stored)
        let path = Config.policyPath()
        let folder = Py.split(path).0
        if let failure = Py.makedirs(folder.isEmpty ? "." : folder) { throw Py.Failure(message: failure) }
        if let failure = Py.replace(path, with: text) { throw Py.Failure(message: failure) }
        return shaped
    }

    /// `config.audit_path`: the configured path, or audit.jsonl in the state folder.
    func auditPath() -> String {
        Audit.path(policy)
    }
}

/// The approvals file as `--manage` reads and changes it.
enum ManagedApprovals {
    /// `config.load_approvals`: the temporary approvals on file, each an object.
    /// Anything else in there (an earlier version kept "always" answers in it) is not
    /// an approval, and a file that cannot be read holds none.
    static func load() -> [(key: String, value: OrderedJSON)] {
        guard Config.isFile(Config.approvalsPath()), case .object(let pairs)? = try? Py.load(Config.approvalsPath())
        else { return [] }
        return pairs.filter { if case .object = $0.value { return true } else { return false } }
    }

    /// `config.approval_active` for one on file: in force until its moment has passed.
    static func active(_ grant: OrderedJSON) -> Bool {
        guard let moment = Py.float(grant["until"].map { $0.plain } ?? 0) else { return false }
        return moment > Date().timeIntervalSince1970
    }

    /// `config.remove_approvals`: forget the approvals stored under `keys`, or every
    /// one; returns each removed key once, in sorted order.
    static func remove(_ keys: [String]?) throws -> [String] {
        let stored = load()
        let held = Set(stored.map(\.key))
        let wanted = keys.map { held.intersection($0) } ?? held
        let gone = wanted.sorted(by: Py.before)
        if gone.isEmpty { return [] }
        let left = stored.filter { !wanted.contains($0.key) }
        if let failure = Py.replace(Config.approvalsPath(), with: Py.dumps(.object(left), sortKeys: true, ensureASCII: true)) {
            throw Py.Failure(message: failure)
        }
        return gone
    }
}

extension Guard {
    /// One step of removing the LaunchAgent: a job to unload, or a plist to delete.
    struct RemovalStep: Equatable {
        enum Kind: String { case bootout, remove }
        let kind: Kind
        /// The launchd target to unload, or the plist to delete.
        let target: String
        let label: String
        /// One installed under a label the project no longer uses.
        let legacy: Bool
    }

    /// What `--remove-agent` does, in order, as things stand: the agents left from an
    /// earlier label first, then this one. The job is unloaded whether or not its
    /// plist is still there.
    static func removalPlan() -> [RemovalStep] {
        var steps: [RemovalStep] = []
        for label in legacyAgentLabels where Config.isFile(agentPlistPath(label)) {
            steps.append(RemovalStep(kind: .bootout, target: domain() + "/" + label, label: label, legacy: true))
            steps.append(RemovalStep(kind: .remove, target: agentPlistPath(label), label: label, legacy: true))
        }
        steps.append(RemovalStep(kind: .bootout, target: agentTarget(), label: agentLabel, legacy: false))
        if Config.isFile(agentPlistPath()) {
            steps.append(RemovalStep(kind: .remove, target: agentPlistPath(), label: agentLabel, legacy: false))
        }
        return steps
    }

    /// What deleting a plist leaves to say: a line for the log, and the reason the
    /// removal stops there. Only this agent's own plist stops it.
    static func removalWords(_ step: RemovalStep, failure: String?) -> (log: String?, stop: String?) {
        switch (step.legacy, failure) {
        case (true, nil): return ("retired legacy LaunchAgent \(step.label)", nil)
        case (true, let failure?): return ("could not remove legacy LaunchAgent \(step.target): \(failure)", nil)
        case (false, nil): return ("removed \(step.target)", nil)
        case (false, let failure?): return (nil, "could not remove \(step.target): \(failure)")
        }
    }

    /// Unload the LaunchAgent and delete its plist, and those of earlier labels.
    static func uninstallAgent(_ log: Log? = nil) -> (Bool, String) {
        guard shimEntry() != nil else { return (false, noStandIn) }
        for step in removalPlan() {
            if step.kind == .bootout {
                _ = Shell.run([launchctl, "bootout", step.target], timeout: 30)
                continue
            }
            let failure = unlink(step.target) == 0 ? nil : Py.osError(errno, step.target)
            let (line, stop) = removalWords(step, failure: failure)
            if let line { log?(line) }
            if let stop { return (false, stop) }
        }
        return (true, "LaunchAgent removed")
    }
}

extension CommandLineTool {
    /// `--manage OP`: the answer as JSON; exit 1 with {"ok": false, "error"} when the
    /// operation failed or was refused.
    static func manage(_ operation: String) -> Int32 {
        var input: Data?
        if Manage.readingInput.contains(operation), isatty(STDIN_FILENO) == 0 {
            input = FileHandle.standardInput.readDataToEndOfFile()
        }
        let (status, answer) = Manage.run(operation, input: input)
        if status == 2 {
            Terminal.err("error: \(Service.string(answer["error"]))")
            return 2
        }
        Terminal.out(Manage.json(answer, status: status))
        return status
    }

    /// `--remove-agent`. The resident process goes first, or it would linger holding
    /// a bridge to a service that is gone.
    static func removeAgent() -> Int32 {
        _ = Daemon.stop()
        let (ok, detail) = Guard.uninstallAgent(Terminal.log)
        Terminal.out(detail)
        return ok ? 0 : 1
    }

    /// `--manage` takes one of the operations, as the Python engine's argparse checks it.
    static func manageProblem(_ given: String?) -> String? {
        guard let given else { return "argument --manage: expected one argument" }
        if Manage.operations.contains(given) { return nil }
        return "argument --manage: invalid choice: \(Py.repr(given)) (choose from "
            + Manage.operations.map(Py.repr).joined(separator: ", ") + ")"
    }
}

extension DebugDump {
    /// The dumps for `--manage` and `--remove-agent`, or nil for a name that is not one.
    /// None of them changes a file or reaches launchd.
    static func manage(_ name: String) -> Int32? {
        switch name {
        case "py-json":
            // {"texts": [base64], "files": [base64], "floats": [...], "errors": [[code, path, other?]]}:
            // what Python's json.loads (of stdin, of a file), float() and OSError make of each.
            let asked = JSON.object(Terminal.input()) ?? [:]
            func read(_ text: () throws -> String) -> [String: Any] {
                do {
                    let value = try Py.loads(try text())
                    return ["dump": Py.dumps(value), "sorted": Py.dumps(value, sortKeys: true, ensureASCII: true),
                            "repr": Py.repr(value), "str": Py.str(value)]
                } catch {
                    return ["error": Manage.message(error)]
                }
            }
            // Texts come base64 too: a leading U+FEFF does not survive a JSON string here.
            let texts = (asked["texts"] as? [String] ?? []).map { encoded in
                read { try Py.decodeUTF8(Data(base64Encoded: encoded) ?? Data()) }
            }
            let files = (asked["files"] as? [String] ?? []).map { encoded in
                read { Py.universalNewlines(try Py.decodeUTF8(Data(base64Encoded: encoded) ?? Data())) }
            }
            let floats: [Any] = (asked["floats"] as? [String] ?? []).map { text -> Any in
                guard let number = Py.float(text) else { return NSNull() }
                return Py.floatRepr(number)
            }
            let errors = (asked["errors"] as? [[Any]] ?? []).map { error in
                Py.osError(Int32((error.first as? Int) ?? 0), error.count > 1 ? error[1] as? String : nil,
                           error.count > 2 ? error[2] as? String : nil)
            }
            Terminal.out(JSON.dumps(["texts": texts, "files": files, "floats": floats, "errors": errors], indent: 2))
        case "remove-agent":
            // {"failure": "..."}: what `--remove-agent` would do here and now, and what it
            // would say about each plist, deleted or not. Nothing is unloaded or deleted.
            let failure = (JSON.object(Terminal.input()) ?? [:])["failure"] as? String ?? "failed"
            let plan = Guard.removalPlan()
            let words: [[Any]] = plan.filter { $0.kind == .remove }.flatMap { step in
                [nil, failure].map { given -> [Any] in
                    let (line, stop) = Guard.removalWords(step, failure: given)
                    return [line ?? NSNull(), stop ?? NSNull()]
                }
            }
            Terminal.out(JSON.dumps(["steps": plan.map { [$0.kind.rawValue, $0.target] }, "words": words,
                                     "done": "LaunchAgent removed"], indent: 2))
        default:
            return nil
        }
        return 0
    }
}
