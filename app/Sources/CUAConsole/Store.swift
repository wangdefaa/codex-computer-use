import AppKit
import CUAEngine
import Foundation
import Observation

/// Something on the overview that the user should look at.
struct Attention: Identifiable {
    enum Level { case problem, warning, info }

    let id: String
    let level: Level
    /// Where the matter is dealt with, when that is a page of this app.
    let page: Page?
    let text: String

    init(id: String, level: Level, page: Page? = nil, text: String) {
        self.id = id
        self.level = level
        self.page = page
        self.text = text
    }
}

/// Everything the windows show, and the only place that calls the engine.
@MainActor
@Observable
final class Store {
    static let bundleID = "com.codex-computer-use.console"

    var page = Page.overview
    var activityFilter = ActivityFilter.notable

    var engine: Engine?
    var engineVersion = ""
    var startupError: String?
    /// Why `cua` cannot be run (for the status page's commands and the guide);
    /// everything else runs in-process through `CUAEngine` and keeps working.
    var cliError: String?

    var stored: [String: Any] = [:]
    var saved = PolicyDraft()
    var draft = PolicyDraft()
    var policyError: String?
    var saveError: String?
    var saving = false
    /// True for a moment after a save went through: the bar says so before it leaves.
    private(set) var justSaved = false
    @ObservationIgnored private var saves = 0
    /// Set while the user is asked whether "open" is really what they want.
    var confirmingOpenMode = false

    var approvals: [Approval] = []
    var records: [AuditRecord] = []
    /// Whether the service has its two system permissions, as far as the log tells.
    private(set) var serviceAccess = ServiceAccess.unknown
    var screenshots: [URL] = []
    var status: [String: Any] = [:]
    var http: HTTPStatus?
    var statusLoading = false
    var commandOutput = ""
    var commandRunning = false
    var installedApps: [InstalledApp] = []

    /// The floating live picture of the window being worked on; inert until it is
    /// turned on in the settings.
    let pip = PictureInPicture()

    var runtime: RuntimeInfo?
    var releases: [Release] = []
    var feedChecked = false
    var feedLoading = false
    var feedError: String?
    var job: RuntimeJob?

    private(set) var paths: [String: Any] = [:]
    private var stamps: [String: String] = [:]
    private var timer: Timer?

    var unsaved: Bool { draft != saved }
    /// Whether the bar at the bottom of a page is up: an edit waits, a save failed,
    /// or one has just gone through.
    var saveBarShown: Bool { unsaved || saveError != nil || justSaved }
    var policyPath: String { paths["policy"] as? String ?? "" }
    var auditPath: String { paths["audit"] as? String ?? "" }
    var screenshotsPath: String { paths["screenshots"] as? String ?? "" }
    var statePath: String { paths["state"] as? String ?? "" }
    var serviceRunning: Bool { !((status["servicePids"] as? [Any]) ?? []).isEmpty }
    /// What System Settings calls the service; the installed runtime says, and older
    /// and newer builds have not agreed on it.
    var serviceName: String {
        let name = runtime?.serviceName ?? ""
        return name.isEmpty ? "ChatGPT Computer Use" : name
    }
    var approvalPending: Bool { (status["approvalPending"] as? Bool) ?? false }
    /// True when this app, not `osascript`, is what draws the engine's approval dialog.
    var drawsApprovals: Bool { ((status["approvalDialog"] as? String) ?? "osascript") != "osascript" }

    func start() {
        guard timer == nil else { return }
        installedApps = AppCatalog.scan(excluding: Self.bundleID)
        Task { await connect() }
        timer = Timer.scheduledTimer(withTimeInterval: 2, repeats: true) { [weak self] _ in
            Task { @MainActor in await self?.followFiles() }
        }
    }

    /// Locate `cua` (for commands and the guide) and read everything once.
    func connect() async {
        do {
            engine = Engine(location: try Engine.locator())
            cliError = nil
        } catch {
            engine = nil
            cliError = error.localizedDescription
        }
        do {
            paths = try await Engine.manage("paths")
            engineVersion = paths["version"] as? String ?? ""
            startupError = nil
        } catch {
            startupError = error.localizedDescription
            return
        }
        stamps = [:]
        await followFiles()
        pip.follow(audit: auditPath)
        await reloadStatus()
        await reloadRuntime()
    }

    // MARK: following the files

    /// Reload whatever changed on disk since the last look.
    private func followFiles() async {
        guard startupError == nil, !paths.isEmpty else { return }
        if changed("policy", policyPath) { await reloadPolicy() }
        if changed("approvals", paths["approvals"] as? String ?? "") { await reloadApprovals() }
        if changed("audit", auditPath) { reloadAudit() }
        if changed("screenshots", screenshotsPath) { reloadScreenshots() }
    }

    private func changed(_ name: String, _ path: String) -> Bool {
        let attributes = try? FileManager.default.attributesOfItem(atPath: path)
        let date = (attributes?[.modificationDate] as? Date)?.timeIntervalSince1970 ?? 0
        let stamp = "\(date)-\(attributes?[.size] ?? 0)"
        defer { stamps[name] = stamp }
        return stamps[name] != stamp
    }

    // MARK: policy

    func reloadPolicy() async {
        do {
            let held = try await Engine.manage("policy-get")
            stored = held["stored"] as? [String: Any] ?? [:]
            policyError = held["error"] as? String
            let policy = (held["policy"] ?? held["defaults"]) as? [String: Any] ?? [:]
            let read = PolicyDraft(policy: policy)
            // Keep what the user is in the middle of, plus whatever the engine has
            // put on a list meanwhile (an "always allow" from its dialog).
            if unsaved {
                draft.adopt(additionsIn: read, since: saved)
            } else {
                draft = read
            }
            saved = read
        } catch {
            policyError = error.localizedDescription
        }
    }

    func revert() {
        draft = saved
        saveError = nil
    }

    /// Save, after one more question when the change is to allow everything.
    func requestSave() {
        if draft.mode == "open" && saved.mode != "open" {
            confirmingOpenMode = true
        } else {
            Task { await save() }
        }
    }

    /// Put the draft into the file as it is now, through the engine's own check.
    func save() async {
        guard !saving else { return }
        saving = true
        defer { saving = false }
        do {
            let held = try await Engine.manage("policy-get")
            let current = held["stored"] as? [String: Any] ?? [:]
            let answer = try await Engine.manage("policy-set", sending: draft.merged(into: current))
            if let policy = answer["policy"] as? [String: Any] {
                saved = PolicyDraft(policy: policy)
                draft = saved
            }
            saveError = nil
            policyError = nil
            stamps["policy"] = nil
            saidSaved()
        } catch {
            saveError = error.localizedDescription
        }
    }

    /// Say "saved" for `Motion.savedFor` seconds; a later save starts the time again.
    private func saidSaved() {
        saves += 1
        let mine = saves
        justSaved = true
        Task {
            try? await Task.sleep(for: .seconds(Motion.savedFor))
            if mine == saves { justSaved = false }
        }
    }

    /// Replace a policy file that cannot be read with the defaults.
    func resetPolicy() async {
        do {
            _ = try await Engine.manage("policy-set", sending: [:])
            saveError = nil
            draft = PolicyDraft()
            saved = draft
            await reloadPolicy()
        } catch {
            saveError = error.localizedDescription
        }
    }

    // MARK: approvals

    func reloadApprovals() async {
        let listed = (try? await Engine.manage("approvals"))?["approvals"] as? [[String: Any]] ?? []
        approvals = listed.compactMap(Approval.init)
    }

    func revoke(_ keys: [String]?) async {
        let request: [String: Any] = keys.map { ["keys": $0] } ?? ["all": true]
        _ = try? await Engine.manage("approval-revoke", sending: request)
        await reloadApprovals()
    }

    /// True when the list an approval would be promoted to already covers it.
    func listed(_ approval: Approval) -> Bool {
        let wanted = approval.target.lowercased()
        if approval.isSite {
            let hosts = approval.level == "write" ? saved.browserWrite
                                                  : saved.browserRead + saved.browserWrite
            return hosts.contains { $0.lowercased() == wanted }
        }
        return saved.allow.contains { $0.lowercased() == wanted }
    }

    /// Turn an answer given to the dialog into an entry on the list it belongs to:
    /// the allow list for an app, the read or write list for a site. The policy file
    /// is written at once (other edits waiting in the draft stay waiting), and the
    /// approval, now redundant, is revoked.
    func promote(_ approval: Approval) async {
        guard policyError == nil else { return }
        if approval.isSite, approval.target.unicodeScalars.contains("*") {
            saveError = L("包含 * 的主机名不能加入允许名单。",
                          "A host containing '*' cannot be added to an allow list.")
            return
        }
        do {
            let held = try await Engine.manage("policy-get")
            var current = held["stored"] as? [String: Any] ?? [:]
            if approval.isSite {
                let list = approval.level == "write" ? "write" : "read"
                var browser = current["browser"] as? [String: Any] ?? [:]
                var hosts = browser[list] as? [String] ?? []
                if !hosts.contains(approval.target) { hosts.append(approval.target) }
                browser[list] = hosts
                current["browser"] = browser
                if list == "write" {
                    if !draft.browserWrite.contains(approval.target) { draft.browserWrite.append(approval.target) }
                } else if !draft.browserRead.contains(approval.target) {
                    draft.browserRead.append(approval.target)
                }
            } else {
                var allow = current["allow"] as? [String] ?? []
                if !allow.contains(where: { $0.lowercased() == approval.target.lowercased() }) {
                    allow.append(approval.target)
                }
                current["allow"] = allow
                if !draft.allow.contains(where: { $0.lowercased() == approval.target.lowercased() }) {
                    draft.allow.append(approval.target)
                }
            }
            _ = try await Engine.manage("policy-set", sending: current)
            saveError = nil
            await reloadPolicy()
            await revoke([approval.key])
        } catch {
            saveError = error.localizedDescription
        }
    }

    // MARK: logs and screenshots (read straight from disk; never written here)

    func reloadAudit() {
        var lines: [Substring] = []
        for path in [auditPath + ".1", auditPath] {
            guard let text = try? String(contentsOfFile: path, encoding: .utf8) else { continue }
            lines += text.split(separator: "\n")
        }
        let parsed = lines.enumerated().compactMap { AuditRecord(line: $0.element, number: $0.offset) }
        // Newest first; lines written within the same second keep the file's order.
        records = parsed.sorted {
            let (left, right) = ($0.time ?? .distantPast, $1.time ?? .distantPast)
            return left == right ? $0.id > $1.id : left > right
        }
        serviceAccess = ServiceAccess.read(records)
    }

    func reloadScreenshots() {
        let folder = URL(fileURLWithPath: screenshotsPath)
        let found = (try? FileManager.default.contentsOfDirectory(
            at: folder, includingPropertiesForKeys: nil)) ?? []
        let images = ["jpg", "jpeg", "png", "webp", "gif"]
        screenshots = found.filter { images.contains($0.pathExtension.lowercased()) }
            .sorted { $0.lastPathComponent > $1.lastPathComponent }
    }

    // MARK: status and commands

    func reloadStatus() async {
        guard !statusLoading else { return }
        statusLoading = true
        defer { statusLoading = false }
        if let report = try? await Engine.manage("status") { status = report }
        let turn = httpTurn
        let report = await Engine.httpStatus()
        if turn == httpTurn { http = report }
    }

    /// The HTTP listener alone, for the page that shows nothing else.
    func reloadHTTP() async {
        guard !commandRunning else { return }
        let turn = httpTurn
        let report = await Engine.httpStatus()
        guard turn == httpTurn, !commandRunning else { return }
        http = report
    }

    /// Run a command whose output is meant to be read, then refresh the status.
    func run(_ arguments: [String]) async {
        guard let engine, !commandRunning else { return }
        commandRunning = true
        commandOutput = ""
        defer { commandRunning = false }
        do {
            commandOutput = try await engine.text(arguments)
        } catch {
            commandOutput = error.localizedDescription
        }
        await reloadStatus()
    }

    /// What `cua` is asked for to turn the listener on (at `port` and `bind` when
    /// they are given, else where it was, else the usual place) or off.
    static func httpArguments(on: Bool, port: Int? = nil, bind: String? = nil) -> [String] {
        guard on else { return ["--remove-http"] }
        return ["--install-http"] + (port.map { ["--port", String($0)] } ?? []) + (bind.map { ["--bind", $0] } ?? [])
    }

    /// Turn the HTTP LaunchAgent on (`--install-http`) or off (`--remove-http`) via
    /// the located `cua` binary, then re-read the HTTP status report. On again with a
    /// port or an address is how the listener is moved.
    func setHTTP(_ on: Bool, port: Int? = nil, bind: String? = nil) async {
        guard let engine, !commandRunning else { return }
        commandRunning = true
        await runHTTP(Self.httpArguments(on: on, port: port, bind: bind), using: engine)
    }

    /// Synchronous entry for the switch so `commandRunning` blocks a second flip
    /// before the async task begins.
    func toggleHTTP(_ on: Bool, port: Int? = nil, bind: String? = nil) {
        guard let engine, !commandRunning else { return }
        commandRunning = true
        Task { await runHTTP(Self.httpArguments(on: on, port: port, bind: bind), using: engine) }
    }

    /// Replace the token: with `custom`, or with a new random one when it is nil.
    /// The token goes to `cua` on its stdin, never as an argument, and is kept
    /// nowhere here.
    func replaceHTTPToken(_ custom: String?) async {
        guard let engine, !commandRunning else { return }
        commandRunning = true
        await runHTTP([custom == nil ? "--new-http-token" : "--set-http-token"],
                      input: custom.map { Data($0.utf8) }, using: engine,
                      done: L("令牌已更换，客户端要用新令牌重新登记。",
                              "The token was replaced; clients must be registered again with the new one."))
    }

    /// What the HTTP panel says about the last thing it was asked to do: nothing, a
    /// line of news, or why it failed.
    private(set) var httpNote = ""
    private(set) var httpFailed = false
    /// Counts the commands that change the listener: a report asked for before one
    /// and answered after it is of the listener as it was, and is dropped.
    @ObservationIgnored private var httpTurn = 0

    private func runHTTP(_ arguments: [String], input: Data? = nil, using engine: Engine,
                         done: String = "") async {
        commandOutput = ""
        httpNote = ""
        httpFailed = false
        httpTurn += 1
        defer { commandRunning = false }
        var said = done
        do {
            let output = try await engine.run(arguments, input: input)
            if output.status != 0 {
                commandOutput = output.stderr.isEmpty
                    ? L("命令失败（退出码 \(output.status)）", "Command failed (exit \(output.status))")
                    : output.stderr
            } else if let answer = try? JSONSerialization.jsonObject(with: output.stdout) as? [String: Any],
                      answer["tokenReplaced"] as? Bool == true {
                // The engine gives a listener that moves a new token. Said here, or the
                // clients registered again with the old one are refused with no word why.
                said = L("已搬到新位置，令牌已换，客户端要重新登记。",
                         "Moved, with a new token: register the clients again.")
            }
        } catch {
            commandOutput = error.localizedDescription
        }
        if commandOutput.isEmpty {
            httpNote = said
        } else {
            // What the engine said, less its own name and the lines it logs as it goes.
            let words = commandOutput.split(separator: "\n").map(String.init)
                .filter { !$0.hasPrefix("[codex-computer-use]") }
                .map { $0.replacingOccurrences(of: "codex-computer-use: ", with: "")
                         .replacingOccurrences(of: "error: ", with: "") }
            httpNote = words.last ?? commandOutput
            httpFailed = true
        }
        http = await Engine.httpStatus()
    }

    func app(for entry: String) -> InstalledApp? {
        AppCatalog.find(entry, in: installedApps)
    }

    // MARK: runtime

    func reloadRuntime() async {
        guard let report = try? await Engine.manage("vendor") else { return }
        runtime = RuntimeInfo(report)
    }

    /// Ask the distribution feed what it offers. Reads a list; downloads nothing.
    func checkFeed() async {
        guard !feedLoading else { return }
        feedLoading = true
        defer { feedLoading = false }
        do {
            let answer = try await Engine.manage("vendor-feed")
            releases = (answer["releases"] as? [[String: Any]] ?? []).compactMap(Release.init)
            feedError = nil
            feedChecked = true
        } catch {
            feedError = error.localizedDescription
        }
    }

    /// Download `version` from the feed and put it in place of the runtime in use.
    func install(_ release: Release) async {
        let version = release.version
        await replaceRuntime(L("安装 Codex \(version) 的运行时", "Installing the runtime of Codex \(version)")) { log in
            Vendor.fetch(version, force: true, log)
        }
    }

    func copyRuntime() async {
        await replaceRuntime(L("从本机的 Codex 复制运行时", "Copying the runtime from the Codex on this Mac")) { log in
            Vendor.install(force: true, log)
        }
    }

    func restoreRuntime() async {
        await replaceRuntime(L("还原上一份运行时", "Restoring the previous runtime")) { log in
            Vendor.restore(nil, log)
        }
    }

    /// Run one of the engine library's runtime replacements off the main thread,
    /// showing what it reports as it goes. The library checks signatures and team id
    /// before anything is swapped, keeps the replaced runtime, and retires whatever
    /// still ran it.
    private func replaceRuntime(_ title: String,
                                _ work: @escaping (@escaping Vendor.Log) -> (ok: Bool, detail: String)) async {
        guard !(job?.running ?? false) else { return }
        job = RuntimeJob(title: title)
        let (ok, detail) = await withCheckedContinuation { continuation in
            DispatchQueue.global(qos: .userInitiated).async {
                let result = work { line in
                    DispatchQueue.main.async {
                        MainActor.assumeIsolated { self.job?.take(line) }
                    }
                }
                continuation.resume(returning: result)
            }
        }
        // The lines above arrive through the main queue; let the last ones land.
        await withCheckedContinuation { waiting in DispatchQueue.main.async { waiting.resume() } }
        job?.failed = !ok
        if !ok {
            for line in detail.split(separator: "\n", omittingEmptySubsequences: true) {
                job?.take(String(line))
            }
        }
        job?.fraction = nil
        job?.running = false
        await reloadRuntime()
        await reloadStatus()
    }

    // MARK: overview

    var attention: [Attention] {
        var items: [Attention] = []
        if let startupError {
            items.append(Attention(id: "engine", level: .problem, page: .status, text: startupError))
            return items
        }
        if let cliError {
            items.append(Attention(id: "cli", level: .warning, page: .status, text: cliError))
        }
        if policyError != nil {
            items.append(Attention(id: "policy", level: .problem, page: .permissions, text:
                L("策略文件无法使用，所有工具都被拒绝。",
                  "The policy file cannot be used; every tool is refused.")))
        }
        if let runtime, !runtime.installed {
            items.append(Attention(id: "runtime", level: .problem, page: .runtime, text:
                L("还没有安装运行时。", "No runtime is installed yet.")))
        }
        if case .denied = serviceAccess {
            items.append(Attention(id: "access", level: .problem, page: .status, text:
                L("最近一次调用被拒：「\(serviceName)」没有系统权限。",
                  "The last call was refused: \(serviceName) lacks its system permissions.")))
        }
        if approvalPending {
            items.append(Attention(id: "pending", level: .info, text:
                L("有一个授权弹窗在等你回答。", "An approval dialog is waiting for you.")))
        }
        if saved.mode == "open" {
            items.append(Attention(id: "open", level: .warning, page: .permissions, text:
                L("当前是「全部放行」。", "The mode is Open.")))
        }
        if !saved.auditEnabled {
            items.append(Attention(id: "audit", level: .info, page: .settings, text:
                L("日志已关闭。", "The log is off.")))
        }
        return items
    }

    /// Refusals of the last day, newest first.
    var recentRefusals: [AuditRecord] {
        let since = Date().addingTimeInterval(-86_400)
        return records.filter { $0.kind == .refused && ($0.time ?? .distantPast) > since }
    }
}
