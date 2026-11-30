import AppKit
import CUAEngine
import SwiftUI

/// Ways to run without a person: a check of the engine round trip, pictures of every
/// page, and the pure HTTP setup command.
@MainActor
enum Headless {
    /// Print the HTTP MCP registration command for `URL` and `TOKEN-FILE` and exit.
    /// Reads no file, asks nothing of launchd, starts nothing.
    nonisolated static func httpCommand(_ arguments: [String]) -> Never {
        guard arguments.count == 2 else {
            FileHandle.standardError.write(Data("usage: CUAConsole --http-command URL TOKEN-FILE\n".utf8))
            exit(2)
        }
        let command = HTTPStatus.command(url: arguments[0], tokenFile: arguments[1])
        FileHandle.standardOutput.write(Data((command + "\n").utf8))
        exit(0)
    }

    nonisolated static func selftest() -> Never {
        Task { @MainActor in
            let passed = await runSelftest()
            exit(passed ? 0 : 1)
        }
        RunLoop.main.run()
        exit(1)
    }

    /// Edit, save, be refused and revoke, against whatever state directory the
    /// environment names (use a scratch one: this writes).
    static func runSelftest() async -> Bool {
        var failed: [String] = []
        func check(_ label: String, _ passed: Bool, _ detail: String = "") {
            print("  [\(passed ? "PASS" : "FAIL")] \(label)\(passed ? "" : "  <- " + detail)")
            if !passed { failed.append(label) }
        }
        // The `codex` the service finds is the engine's to write, never this app's.
        let environment = ProcessInfo.processInfo.environment
        let wrapper = (environment["CUA_MCP_STATE_DIR"] ?? NSHomeDirectory() + "/.codex-computer-use") + "/bin/codex"
        let wrapperBefore = FileManager.default.contents(atPath: wrapper)
        let store = Store()
        await store.connect()
        check("the engine is found and answers", store.startupError == nil && !store.statePath.isEmpty,
              store.startupError ?? "missing state path")
        guard store.startupError == nil && !store.statePath.isEmpty else { return false }
        if let cli = store.engine {
            print("      engine: \(cli.location.binary) (\(cli.location.source)), v\(store.engineVersion)")
            let bundle = Bundle.main.bundleURL.resolvingSymlinksInPath()
            let inBundle = bundle.pathExtension == "app"
            let expectedBundled = bundle.appendingPathComponent("Contents/MacOS/cua").path
            let bundleMatch = !inBundle || cli.location.source == "environment"
                || (cli.location.source == "bundled" && cli.location.binary == expectedBundled)
            check("the located engine is an executable file (and this bundle's Contents/MacOS/cua)",
                  Engine.isExecutableFile(cli.location.binary) && bundleMatch,
                  "\(cli.location.binary) (\(cli.location.source))")
            do {
                let version = try await cli.run(["--version"])
                let printed = String(decoding: version.stdout, as: UTF8.self)
                    .trimmingCharacters(in: .whitespacesAndNewlines)
                check("the located engine answers --version with status 0",
                      version.status == 0 && printed == store.engineVersion,
                      "status=\(version.status) stdout=\(printed) stderr=\(version.stderr)")
            } catch {
                check("the located engine answers --version with status 0", false, error.localizedDescription)
            }
        } else {
            print("      engine: in-process CUAEngine (no cua binary), v\(store.engineVersion)")
        }

        store.draft.mode = "ask"
        store.draft.allow = ["com.apple.TextEdit"]
        store.draft.browserRead = ["github.com"]
        store.draft.browserOff = true
        store.draft.approvalsMinutes = 45
        await store.save()
        check("a draft is saved", store.saveError == nil && !store.unsaved, store.saveError ?? "still unsaved")
        check("for a moment after a save the bar stays up to say so",
              store.justSaved && store.saveBarShown
                && SaveBar.saying(error: false, unsaved: false) == .saved
                && SaveBar.saying(error: false, unsaved: true) == .waiting
                && SaveBar.saying(error: true, unsaved: true) == .failed
                && SaveBar.saying(error: true, unsaved: false) == .failed)
        let written = (try? JSONSerialization.jsonObject(
            with: Data(contentsOf: URL(fileURLWithPath: store.policyPath)))) as? [String: Any] ?? [:]
        check("the file holds it", written["mode"] as? String == "ask"
              && (written["deny"] as? [String] ?? []) == ["browser"]
              && ((written["approvals"] as? [String: Any])?["temporary_minutes"] as? Int) == 45,
              "\(written)")

        store.draft.mode = "anything"
        await store.save()
        check("a draft the engine refuses is not written", store.saveError != nil
              && ((try? String(contentsOfFile: store.policyPath, encoding: .utf8)) ?? "").contains("\"ask\""),
              store.saveError ?? "no error")
        check("a save that failed keeps the bar up for as long as it is not put right", store.saveBarShown)
        store.revert()
        check("revert goes back to what the file holds", store.draft.mode == "ask" && !store.unsaved)
        try? await Task.sleep(for: .seconds(Motion.savedFor + 0.4))
        check("with nothing waiting and nothing wrong, the bar leaves", !store.justSaved && !store.saveBarShown)

        await store.reloadApprovals()
        let before = store.approvals.count
        if let first = store.approvals.first {
            await store.revoke([first.key])
            check("an approval is revoked", store.approvals.count == before - 1, "\(store.approvals.count)")
        }
        // An approval moved onto its list: written at once, the approval gone, and
        // an edit that was waiting in the draft still waiting.
        if let app = store.approvals.first(where: { !$0.isSite }) {
            store.draft.screenshotsKeep = 7
            await store.promote(app)
            let allow = Self.policyFile(store)["allow"] as? [String] ?? []
            check("an approved app is moved onto the allow list", allow.contains(app.target)
                  && !store.approvals.contains { $0.key == app.key } && store.saveError == nil,
                  "\(allow) \(store.saveError ?? "")")
            check("which leaves other unsaved edits alone", store.unsaved && store.draft.screenshotsKeep == 7
                  && (Self.policyFile(store)["screenshots_keep"] as? Int) != 7)
            store.revert()
        }
        if let site = store.approvals.first(where: { $0.isSite && !$0.target.contains("*") }) {
            await store.promote(site)
            let browser = Self.policyFile(store)["browser"] as? [String: Any] ?? [:]
            let hosts = browser[site.level == "write" ? "write" : "read"] as? [String] ?? []
            check("an approved site is moved onto its list", hosts.contains(site.target)
                  && !store.approvals.contains { $0.key == site.key }, "\(browser)")
        }
        // Follow-up D: promoting a wildcard host approval is refused and never writes '*' into policy.json.
        let beforeStarPolicy = try? Data(contentsOf: URL(fileURLWithPath: store.policyPath))
        var starRefused = false, subRefused = false
        if let wildcardStar = Approval(["key": "browser:write:*", "kind": "browser", "target": "*",
                                        "level": "write", "active": true]) {
            await store.promote(wildcardStar)
            starRefused = store.saveError != nil
            store.saveError = nil
        }
        if let wildcardSub = Approval(["key": "browser:read:*.x.example", "kind": "browser",
                                       "target": "*.x.example", "level": "read", "active": true]) {
            await store.promote(wildcardSub)
            subRefused = store.saveError != nil
            store.saveError = nil
        }
        let afterStarPolicy = try? Data(contentsOf: URL(fileURLWithPath: store.policyPath))
        check("promoting a site whose host contains '*' is refused and leaves policy.json untouched",
              starRefused && subRefused && beforeStarPolicy == afterStarPolicy,
              "starRefused=\(starRefused) subRefused=\(subRefused)")
        await store.revoke(nil)
        check("revoking everything leaves none", store.approvals.isEmpty)

        store.reloadAudit()
        check("the audit log shows the saved policy",
              store.records.contains { $0.event == "policy_written" }, "\(store.records.count) records")
        await store.reloadStatus()
        check("status is reported", store.status["policyMode"] as? String == "ask", "\(store.status["policyMode"] ?? "nil")")
        await store.reloadRuntime()
        check("the runtime is reported", store.runtime != nil && !(store.runtime?.home.isEmpty ?? true),
              "\(String(describing: store.runtime))")
        let emptyRuntime = RuntimeInfo(["home": "/tmp/x", "inUse": NSNull(),
                                        "service": ["path": "/tmp/x/Codex Computer Use.app"]])
        check("an incomplete runtime without inUse is not treated as installed",
              !emptyRuntime.installed)
        if let hint = store.status["vendorHint"] as? String {
            check("in-process runtime hint names no CLI command and points to the Runtime page",
                  !hint.contains("--fetch-vendor") && !hint.contains("--install-vendor")
                    && !hint.contains("CUAConsole") && hint.contains("Runtime") && hint.contains("CUA Console"),
                  hint)
        }

        // What the engine writes while it downloads, as the runtime page takes it.
        var job = RuntimeJob(title: "test")
        for line in ["[fetch-vendor] reading https://example.invalid/appcast.xml",
                     "[fetch-vendor] downloading ChatGPT.zip (632 MB)",
                     "[fetch-vendor]    12.3%      76 MB    5.1 MB/s",
                     "[fetch-vendor]    48.0%     303 MB    5.3 MB/s",
                     "[fetch-vendor] Ed25519 signature valid"] {
            job.take(line)
        }
        check("download progress is read from the engine's lines", job.fraction == nil
              && job.lines.count == 4 && job.lines[2].hasPrefix("48.0%"), "\(job)")
        job = RuntimeJob(title: "test")
        job.take("[fetch-vendor]    12.3%      76 MB    5.1 MB/s")
        check("a progress line sets the bar", job.fraction.map { abs($0 - 0.123) < 0.0001 } ?? false,
              "\(String(describing: job.fraction))")

        // The approval prompt's request, as the engine sends it.
        let asked = PromptRequest(json: Data("""
            {"kind": "app", "name": "TextEdit", "id": "com.apple.TextEdit", "path": null,
             "warning": null, "risk": 2, "timeout": 120, "minutes": 120, "language": "zh"}
            """.utf8))
        check("an approval request is read", asked?.identifier == "com.apple.TextEdit"
              && asked?.risk == "2" && asked?.warning == nil && asked?.timeout == 120
              && asked?.duration == L("2 小时", "2 hours"), "\(String(describing: asked))")
        check("a request that names nothing is refused",
              PromptRequest(json: Data("{\"kind\": \"read\"}".utf8)) == nil
              && PromptRequest(json: Data("{\"kind\": \"sudo\", \"host\": \"a.b\"}".utf8)) == nil
              && PromptRequest(json: Data("nonsense".utf8)) == nil)
        check("a terminal and a browser get a risk hint", RiskHint.app("com.apple.Terminal") != nil
              && RiskHint.app("com.google.Chrome") != nil && RiskHint.app("com.apple.TextEdit") == nil)
        check("paths are quoted for a shell", Engine.quoted("/a/cua") == "/a/cua"
              && Engine.quoted("/Applications/CUA Console.app/x") == "'/Applications/CUA Console.app/x'")
        checkPictureInPicture(in: store.statePath, check)
        checkDockIcon(check)
        checkAppearance(check)
        await checkGrant(check)
        await checkHTTP(in: store.statePath, check)
        checkAccess(store, check)

        // Manage operations work without the cua binary; only the CLI error is set.
        let keptLocator = Engine.locator
        defer { Engine.locator = keptLocator }
        Engine.locator = { throw ConsoleEngineError.notFound }
        let noEngine = Store()
        await noEngine.connect()
        check("manage operations work when cua is missing",
              noEngine.engine == nil && noEngine.cliError == ConsoleEngineError.notFound.localizedDescription
                && noEngine.startupError == nil && !noEngine.engineVersion.isEmpty
                && noEngine.status["policyMode"] as? String == "ask" && noEngine.runtime != nil,
              "cliError=\(noEngine.cliError ?? "nil") startupError=\(noEngine.startupError ?? "nil")")
        noEngine.draft.screenshotsKeep = 12
        await noEngine.save()
        check("policy edits save when cua is missing",
              noEngine.saveError == nil && !noEngine.unsaved
                && (Self.policyFile(noEngine)["screenshots_keep"] as? Int) == 12,
              noEngine.saveError ?? "still unsaved")
        Engine.locator = keptLocator

        check("the console neither writes nor changes the codex wrapper in the state folder",
              FileManager.default.contents(atPath: wrapper) == wrapperBefore, wrapper)

        print(failed.isEmpty ? "selftest passed" : "selftest FAILED: \(failed)")
        return failed.isEmpty
    }

    /// The permission marks: what is read off the log, where the listener's log is
    /// shown, and that every page has its place in the sidebar.
    private static func checkAccess(_ store: Store, _ report: (String, Bool, String) -> Void) {
        func check(_ label: String, _ passed: Bool, _ detail: String = "") { report(label, passed, detail) }
        // As the store keeps them: newest first.
        func read(_ lines: [String]) -> ServiceAccess {
            ServiceAccess.read(lines.enumerated()
                .compactMap { AuditRecord(line: Substring($0.element), number: $0.offset) }.reversed())
        }
        func line(_ hour: Int, _ rest: String) -> String {
            "{\"ts\": \"2026-11-30T\(String(format: "%02d", hour)):00:00Z\", \(rest)}"
        }
        func at(_ hour: Int) -> Date? {
            ISO8601DateFormatter().date(from: "2026-11-30T\(String(format: "%02d", hour)):00:00Z")
        }
        let click = "\"event\": \"action\", \"tool\": \"click\", \"app\": \"com.apple.TextEdit\""
        let turnedAway = "\"event\": \"refused\", \"tool\": \"get_app_state\", \"app\": \"TextEdit\", "
            + "\"reason\": \"Computer Use service error: permissions are not granted (-10009)\""
        let offList = "\"event\": \"refused\", \"tool\": \"click\", \"app\": \"Notes\", "
            + "\"reason\": \"Notes is not on the allow list\""
        check("with nothing in the log, whether the service has its permissions is unknown", read([]) == .unknown)
        check("an action the service carried out says it has them, as of then",
              read([line(8, click)]) == .granted(at(8)) && at(8) != nil, "\(read([line(8, click)]))")
        check("a call turned away for want of them says it has not, and the newer of the two is what counts",
              read([line(8, click), line(9, turnedAway)]) == .denied(at(9))
                && read([line(9, turnedAway), line(10, click)]) == .granted(at(10)),
              "\(read([line(8, click), line(9, turnedAway)])) \(read([line(9, turnedAway), line(10, click)]))")
        check("the code alone or the words alone are enough, in any case",
              read([line(8, "\"event\": \"refused\", \"tool\": \"click\", \"reason\": \"error -10009\"")]) == .denied(at(8))
                && read([line(8, "\"event\": \"refused\", \"tool\": \"click\", \"reason\": \"Permissions Are Not Granted\"")]) == .denied(at(8)))
        check("a refusal for another reason says nothing either way",
              read([line(8, offList)]) == .unknown && read([line(8, click), line(9, offList)]) == .granted(at(8)))
        let focused = "\"event\": \"action\", \"tool\": \"focus_app\", \"app\": \"com.apple.TextEdit\""
        let letThrough = "\"event\": \"app_authorised\", \"app\": \"com.apple.TextEdit\", \"display_name\": \"TextEdit\""
        let stale = "\"event\": \"refused\", \"tool\": \"click\", \"app\": \"TextEdit\", "
            + "\"reason\": \"-10005: 99999 is an invalid element ID\""
        check("what the service did not do says nothing: focus_app, a browser action, an approval",
              read([line(8, focused),
                    line(9, "\"event\": \"browser_action\", \"tool\": \"browser_click\", \"host\": \"example.com\""),
                    line(10, "\"event\": \"approval\", \"target\": \"com.apple.TextEdit\", \"answer\": \"always\"")]) == .unknown)
        check("an app let through with no refusal after it was read: that counts, and clears an older refusal",
              read([line(8, letThrough)]) == .granted(at(8))
                && read([line(7, turnedAway), line(8, letThrough)]) == .granted(at(8))
                && read([line(8, letThrough), line(9, letThrough), line(10, stale)]) == .granted(at(8)),
              "\(read([line(8, letThrough)])) \(read([line(7, turnedAway), line(8, letThrough)]))")
        check("let through and then refused, or let through only to be opened, says nothing; refused for want of them says no",
              read([line(8, letThrough), line(9, stale)]) == .unknown
                && read([line(8, letThrough), line(9, focused)]) == .unknown
                && read([line(8, letThrough), line(9, turnedAway)]) == .denied(at(9)),
              "\(read([line(8, letThrough), line(9, stale)])) \(read([line(8, letThrough), line(9, focused)]))")
        check("words that are the caller's or a browser tool's are not taken for the service's",
              read([line(8, "\"event\": \"refused\", \"tool\": \"get_app_state\", \"app\": \"permissions are not granted (-10009)\", "
                            + "\"reason\": \"Computer Use service could not resolve app 'permissions are not granted (-10009)': "
                            + "Invalid app: permissions are not granted (-10009)\"")]) == .unknown
                && read([line(8, "\"event\": \"refused\", \"tool\": \"browser_click\", \"host\": \"example.com\", "
                              + "\"reason\": \"permissions are not granted (-10009)\"")]) == .unknown)
        check("unknown says why: nothing to go by yet, or the log is off; a refusal says what else it can be",
              ServiceAccess.unknown.note(logging: true) != ServiceAccess.unknown.note(logging: false)
                && ServiceAccess.denied(nil).note(logging: true).contains(L("重装启动代理", "reinstall the launch agent"))
                && ServiceAccess.granted(nil).word != ServiceAccess.denied(nil).word)

        // The same through the store, from the log on disk: the overview says so
        // while the service is without them, and stops once an action goes through.
        func append(_ text: String) {
            let descriptor = open(store.auditPath, O_WRONLY | O_APPEND | O_CREAT, 0o600)
            guard descriptor >= 0 else { return }
            let bytes = Array((text + "\n").utf8)
            _ = bytes.withUnsafeBytes { write(descriptor, $0.baseAddress, $0.count) }
            close(descriptor)
            store.reloadAudit()
        }
        // Newer than anything already there, a run before this one included.
        store.reloadAudit()
        let newest = max(Date(), store.records.first?.time ?? .distantPast)
        let later = ISO8601DateFormatter().string(from: newest.addingTimeInterval(60))
        append("{\"ts\": \"\(later)\", \(turnedAway)}")
        let denied = store.serviceAccess
        let warned = store.attention.contains { $0.id == "access" && $0.page == .status }
        let muchLater = ISO8601DateFormatter().string(from: newest.addingTimeInterval(120))
        append("{\"ts\": \"\(muchLater)\", \(click)}")
        check("the store reads it off the log on disk, and the overview warns only while the service is without them",
              { if case .denied = denied { return true } else { return false } }() && warned
                && { if case .granted = store.serviceAccess { return true } else { return false } }()
                && !store.attention.contains { $0.id == "access" },
              "denied=\(denied) warned=\(warned) now=\(store.serviceAccess)")

        check("the listener's log is shown beside its token, wherever that is; else in the data folder",
              HTTPPanel.log(beside: "/a b/state/http-token", else: "/x") == "/a b/state/http.log"
                && HTTPPanel.log(beside: "", else: "/x") == "/x/http.log" && HTTPPanel.log(beside: "", else: "") == "—")

        let listed = Page.groups.flatMap(\.pages)
        check("every page is in the sidebar once, and HTTP has a place of its own after Status",
              listed.count == Page.allCases.count && Set(listed.map(\.rawValue)).count == listed.count
                && listed.firstIndex(of: .http) == listed.firstIndex(of: .status).map { $0 + 1 }
                && !Page.http.title.isEmpty && Page.http.title != Page.status.title,
              "\(listed.map(\.rawValue))")
    }

    /// Picture in picture, as far as it goes without a screen to capture: what is
    /// read from the log, which window is chosen, and how the panel is sized.
    private static func checkPictureInPicture(in folder: String, _ report: (String, Bool, String) -> Void) {
        func check(_ label: String, _ passed: Bool, _ detail: String = "") { report(label, passed, detail) }
        let log = folder + "/pip-selftest.jsonl"
        func append(_ text: String) {
            guard let handle = FileHandle(forWritingAtPath: log) else { return }
            handle.seekToEndOfFile()
            handle.write(Data(text.utf8))
            try? handle.close()
        }
        FileManager.default.createFile(
            atPath: log, contents: Data("{\"app\":\"old.app\",\"event\":\"action\",\"tool\":\"click\"}\n".utf8))
        let tail = ActivityTail(path: log)
        check("picture in picture leaves the log's history alone", tail.poll().isEmpty, "")
        append("{\"app\":\"com.apple.TextEdit\",\"event\":\"app_authorised\",\"risk\":2}\n"
               + "{\"app\":\"a.b\",\"event\":\"refused\",\"tool\":\"click\"}\n"
               + "{\"event\":\"browser_action\",\"host\":\"a.b\",\"tool\":\"click\"}\n"
               + "{\"app\":\"com.apple.TextEdit\",\"event\":\"action\",\"tool\":\"cli")
        var read = tail.poll()
        check("a call the engine is about to make names the app", read.count == 1
              && read.first?.app == "com.apple.TextEdit" && read.first?.tool == "", "\(read)")
        append("ck\"}\n")
        read = tail.poll()
        check("a line is read once it is whole", read.count == 1 && read.first?.tool == "click", "\(read)")
        try? FileManager.default.removeItem(atPath: log + ".1")
        try? FileManager.default.moveItem(atPath: log, toPath: log + ".1")
        FileManager.default.createFile(
            atPath: log, contents: Data("{\"app\":\"com.apple.Notes\",\"event\":\"action\",\"tool\":\"scroll\"}\n".utf8))
        read = tail.poll()
        check("a log that rolled over is read from its start", read.count == 1
              && read.first?.app == "com.apple.Notes", "\(read)")
        try? FileManager.default.removeItem(atPath: log)
        try? FileManager.default.removeItem(atPath: log + ".1")

        func window(_ id: Int, _ pid: Int32, _ x: CGFloat, _ y: CGFloat, _ width: CGFloat, _ height: CGFloat,
                    layer: Int = 0, onScreen: Bool = true) -> ListedWindow {
            ListedWindow(id: CGWindowID(id), pid: pid, layer: layer,
                         bounds: CGRect(x: x, y: y, width: width, height: height), onScreen: onScreen)
        }
        let document = window(1, 10, 0, 0, 900, 600), dialog = window(2, 10, 300, 200, 320, 180)
        let palette = window(3, 10, 0, 0, 400, 300, layer: 3), tip = window(4, 10, 50, 50, 120, 40)
        let another = window(5, 11, 0, 0, 1200, 800), second = window(6, 10, 950, 0, 700, 500)
        let chosen = ListedWindow.target(in: [another, tip, palette, dialog, document], of: [10])
        check("the window chosen is the app's own, behind its dialog", chosen == document, "\(String(describing: chosen))")
        check("of two documents, the one in front",
              ListedWindow.target(in: [second, document], of: [10]) == second)
        // As measured with TextEdit: a new document opened over a taller one, offset
        // by the usual step and so nine tenths inside it.
        let newer = window(9, 10, 367, 161, 673, 439), taller = window(10, 10, 338, 132, 627, 877)
        check("also when it lies mostly over a bigger one",
              ListedWindow.target(in: [newer, taller], of: [10]) == newer)
        let away = window(7, 10, 0, 0, 500, 400, onScreen: false), wider = window(8, 10, 0, 0, 800, 600, onScreen: false)
        check("with none on screen, the largest", ListedWindow.target(in: [another, away, wider], of: [10]) == wider)
        check("an app with no window has no picture", ListedWindow.target(in: [another, tip], of: [10]) == nil)

        let size = PiP.panelSize(width: 380, aspect: 1.6)
        check("the panel keeps the window's shape over its strip", size == NSSize(width: 380, height: 238 + PiP.barHeight)
              && PiP.panelSize(width: 90, aspect: 1.6).width == PiP.minWidth, "\(size)")
        let moved = PiP.fitted(NSRect(x: 1400, y: -50, width: 380, height: 268),
                               into: NSRect(x: 0, y: 0, width: 1440, height: 900))
        check("and stays on the screen", moved == NSRect(x: 1060, y: 0, width: 380, height: 268), "\(moved)")
        let plan = CapturePlan(window: 1, onScreen: true, bounds: document.bounds, pixels: 760, pointer: false)
        check("the stream is left alone until the window changes",
              plan == CapturePlan(window: 1, onScreen: true, bounds: document.bounds, pixels: 760, pointer: false)
              && plan != CapturePlan(window: 1, onScreen: true, bounds: document.bounds.offsetBy(dx: 4, dy: 0),
                                     pixels: 760, pointer: false) && abs(plan.aspect - 1.5) < 0.001)
        check("or another process gets a window, which has to be left out of the picture",
              plan != CapturePlan(window: 1, onScreen: true, bounds: document.bounds, pixels: 760, pointer: false,
                                  crowd: [10, 77]))
    }

    /// The Dock icon's three answers, and the old flag carried over. Against a set
    /// of defaults made for the test, not the person's.
    private static func checkDockIcon(_ report: (String, Bool, String) -> Void) {
        func check(_ label: String, _ passed: Bool, _ detail: String = "") { report(label, passed, detail) }
        let scratch = "com.codex-computer-use.console.selftest"
        let kept = Preferences.store
        UserDefaults.standard.removePersistentDomain(forName: scratch)
        Preferences.store = UserDefaults(suiteName: scratch) ?? .standard
        defer {
            UserDefaults.standard.removePersistentDomain(forName: scratch)
            Preferences.store = kept
        }
        typealias Dock = Preferences.DockIcon
        check("the Dock icon follows the window when asked to", Dock.window.shows(windowOpen: true)
              && !Dock.window.shows(windowOpen: false) && Dock.shown.shows(windowOpen: false)
              && !Dock.hidden.shows(windowOpen: true), "")
        Preferences.store.set(false, forKey: "showDockIcon")
        Preferences.repair()
        check("the old Dock flag is carried over", Preferences.dockIconMode == .hidden
              && Preferences.store.object(forKey: "showDockIcon") == nil, "\(Preferences.dockIconMode)")
        Preferences.store.set(Dock.window.rawValue, forKey: Preferences.dockIcon)
        Preferences.store.set(false, forKey: Preferences.menuBarIcon)
        Preferences.repair()
        check("with no menu bar icon the Dock icon always shows", Preferences.dockIconMode == .shown,
              "\(Preferences.dockIconMode)")
    }

    /// Light, dark or the system's: what is stored, and what the app is then told.
    private static func checkAppearance(_ report: (String, Bool, String) -> Void) {
        func check(_ label: String, _ passed: Bool, _ detail: String = "") { report(label, passed, detail) }
        let scratch = "com.codex-computer-use.console.selftest.appearance"
        let kept = Preferences.store
        let application = NSApplication.shared
        let before = application.appearance
        UserDefaults.standard.removePersistentDomain(forName: scratch)
        Preferences.store = UserDefaults(suiteName: scratch) ?? .standard
        defer {
            UserDefaults.standard.removePersistentDomain(forName: scratch)
            Preferences.store = kept
            application.appearance = before
        }
        typealias Look = Preferences.Appearance
        var told: [String] = []
        for stored in [nil, "light", "dark", "system", "sepia"] as [String?] {
            if let stored {
                Preferences.store.set(stored, forKey: Preferences.appearance)
            } else {
                Preferences.store.removeObject(forKey: Preferences.appearance)
            }
            Preferences.applyAppearance(to: application)
            told.append("\(Preferences.appearanceMode.rawValue):\(application.appearance?.name.rawValue ?? "nil")")
        }
        check("the appearance is the system's unless light or dark is stored, and the app is told which",
              told == ["system:nil", "light:\(NSAppearance.Name.aqua.rawValue)",
                       "dark:\(NSAppearance.Name.darkAqua.rawValue)", "system:nil", "system:nil"]
                && Look.allCases.map(\.rawValue) == ["system", "light", "dark"], "\(told)")
    }

    /// The window that floats beside System Settings: which apps it offers, what a
    /// drag carries, where it goes, and how the window itself is set up. Nothing is
    /// opened and nothing is put on screen.
    private static func checkGrant(_ report: (String, Bool, String) -> Void) async {
        func check(_ label: String, _ passed: Bool, _ detail: String = "") { report(label, passed, detail) }
        var runtime = RuntimeInfo()
        let none = Grant.service(runtime, name: "Service")
        runtime.servicePath = "/a b/Codex Computer Use.app"
        let service = Grant.service(runtime, name: "Service")
        let console = Grant.console(bundle: "/Applications/CUA Console.app")
        let offered = Grant.listed([service, nil, console, service, Grant.Candidate(path: "/gone.app", name: "", purpose: "")],
                                   exists: { $0 != "/gone.app" })
        check("the helper offers the service once its runtime is there, this app when it is a bundle, each once",
              none == nil && Grant.service(nil, name: "Service") == nil
                && service == Grant.Candidate(path: "/a b/Codex Computer Use.app", name: "Service", purpose: Grant.servicePurpose)
                && console?.path == "/Applications/CUA Console.app" && console?.name == "CUA Console"
                && Grant.console(bundle: "/x/.build/out/Products/Release") == nil
                && offered.map(\.path) == ["/a b/Codex Computer Use.app", "/Applications/CUA Console.app"],
              "\(offered.map(\.path))")
        check("each pane is the one System Settings knows by that name",
              Grant.Pane.accessibility.address == "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
                && Grant.Pane.screenRecording.address
                    == "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"
                && Grant.Pane.accessibility.title != Grant.Pane.screenRecording.title, "")

        // What lands on the pasteboard of a drag: the app as a file, as Finder gives it.
        let app = "/System/Applications/TextEdit.app"
        let board = NSPasteboard(name: NSPasteboard.Name("com.codex-computer-use.console.selftest.\(UUID().uuidString)"))
        board.clearContents()
        board.writeObjects([Grant.dragged(app)])
        let read = board.readObjects(forClasses: [NSURL.self], options: [.urlReadingFileURLsOnly: true]) as? [URL]
        let kinds = board.types ?? []
        board.releaseGlobally()
        check("a drag out of the helper carries the app as a file",
              kinds.contains(.fileURL) && read?.map(\.path) == [app], "types=\(kinds.map(\.rawValue)) read=\(read ?? [])")

        let size = NSSize(width: 300, height: 200)
        let screen = NSRect(x: 0, y: 0, width: 1600, height: 1000)
        let right = Grant.frame(size: size, beside: NSRect(x: 300, y: 200, width: 700, height: 600), in: screen)
        let left = Grant.frame(size: size, beside: NSRect(x: 800, y: 200, width: 700, height: 600), in: screen)
        let neither = Grant.frame(size: size, beside: NSRect(x: 100, y: 100, width: 1400, height: 850), in: screen)
        let high = Grant.frame(size: size, beside: NSRect(x: 300, y: 900, width: 700, height: 600), in: screen)
        check("the helper goes beside the Settings window: right, else left, else the screen's edge; never off screen",
              right == NSRect(x: 1012, y: 600, width: 300, height: 200)
                && left == NSRect(x: 488, y: 600, width: 300, height: 200)
                && neither == NSRect(x: 1300, y: 750, width: 300, height: 200)
                && high == NSRect(x: 1012, y: 800, width: 300, height: 200)
                && Grant.cocoa(CGRect(x: 100, y: 50, width: 400, height: 300), mainHeight: 1000)
                    == NSRect(x: 100, y: 650, width: 400, height: 300),
              "right=\(right) left=\(left) neither=\(neither) high=\(high)")

        // The window as it is built, kept off the display.
        let candidates = [Grant.Candidate(path: app, name: "TextEdit", purpose: Grant.servicePurpose),
                          Grant.Candidate(path: "/System/Applications/Preview.app", name: "Preview", purpose: Grant.consolePurpose)]
        let panel = Grant.prepare(.screenRecording, candidates)
        let shown = panel.isVisible
        panel.contentView?.layoutSubtreeIfNeeded()
        try? await Task.sleep(for: .milliseconds(200))
        func handles(_ view: NSView) -> [DragSource] {
            (view as? DragSource).map { [$0] } ?? view.subviews.flatMap(handles)
        }
        let found = panel.contentView.map(handles) ?? []
        let fitting = panel.contentView?.fittingSize ?? .zero
        check("the helper floats over other apps without taking the focus, and has a handle for each app",
              !shown && !panel.isVisible && panel.level == .floating && panel.isFloatingPanel && !panel.hidesOnDeactivate
                && panel.styleMask.contains(.nonactivatingPanel) && panel.isMovableByWindowBackground
                && panel.standardWindowButton(.closeButton) == nil
                && Set(found.map(\.path)) == Set(candidates.map(\.path)) && found.count == candidates.count
                && found.allSatisfy { !$0.mouseDownCanMoveWindow && $0.acceptsFirstMouse(for: nil) }
                && abs(panel.contentRect(forFrameRect: panel.frame).width - Grant.width) <= 1
                && abs(panel.contentRect(forFrameRect: panel.frame).height - fitting.height) <= 1 && fitting.height > 120,
              "shown=\(shown) visible=\(panel.isVisible) level=\(panel.level.rawValue) floating=\(panel.isFloatingPanel) "
                + "hides=\(panel.hidesOnDeactivate) mask=\(panel.styleMask.rawValue) movable=\(panel.isMovableByWindowBackground) "
                + "close=\(panel.standardWindowButton(.closeButton) != nil) "
                + "handles=\(found.map { "\($0.path):\($0.mouseDownCanMoveWindow):\($0.acceptsFirstMouse(for: nil))" }) "
                + "content=\(panel.contentRect(forFrameRect: panel.frame)) fitting=\(fitting)")
        Grant.close()
    }

    /// HTTP command builder, state row wording/tints, read-only status, and `setHTTP`
    /// against a scratch fake engine (never the real `cua`).
    private static func checkHTTP(in folder: String, _ report: (String, Bool, String) -> Void) async {
        func check(_ label: String, _ passed: Bool, _ detail: String = "") { report(label, passed, detail) }
        let files = FileManager.default
        let scratch = folder + "/http-selftest-\(UUID().uuidString)"
        try? files.createDirectory(atPath: scratch, withIntermediateDirectories: true)
        defer { try? files.removeItem(atPath: scratch) }

        func runProcess(_ executable: String, _ arguments: [String],
                        environment: [String: String]? = nil) -> (status: Int32, out: String, err: String) {
            let process = Process()
            process.executableURL = URL(fileURLWithPath: executable)
            process.arguments = arguments
            if let environment { process.environment = environment }
            let stdout = Pipe(), stderr = Pipe()
            process.standardOutput = stdout
            process.standardError = stderr
            process.standardInput = FileHandle.nullDevice
            do {
                try process.run()
            } catch {
                return (-1, "", error.localizedDescription)
            }
            let outData = stdout.fileHandleForReading.readDataToEndOfFile()
            let errData = stderr.fileHandleForReading.readDataToEndOfFile()
            process.waitUntilExit()
            return (process.terminationStatus,
                    String(decoding: outData, as: UTF8.self),
                    String(decoding: errData, as: UTF8.self))
        }

        // 1. Pure HTTP command builder executed through `/bin/sh -c` with a fake `claude`.
        let binDir = scratch + "/bin"
        let argsFile = scratch + "/claude-args.txt"
        let fakeClaude = binDir + "/claude"
        try? files.createDirectory(atPath: binDir, withIntermediateDirectories: true)
        let claudeScript = """
            #!/bin/sh
            : > \(Engine.quoted(argsFile))
            for arg in "$@"; do
              printf '%s\\n' "$arg" >> \(Engine.quoted(argsFile))
            done
            """
        try? (claudeScript + "\n").write(toFile: fakeClaude, atomically: true, encoding: .utf8)
        try? files.setAttributes([.posixPermissions: 0o755], ofItemAtPath: fakeClaude)

        let url = HTTPStatus.defaultURL
        let pathCases: [(label: String, file: String, arg: String)] = [
            ("plain path", scratch + "/a/b/http-token", scratch + "/a/b/http-token"),
            ("path with space", scratch + "/a b/http-token", scratch + "/a b/http-token"),
            ("path with single quote", scratch + "/it's/http-token", scratch + "/it's/http-token"),
            ("path with dollar, backquote and double quote",
             scratch + "/d$HOME/b`uname`/q\"r/http-token",
             scratch + "/d$HOME/b`uname`/q\"r/http-token"),
            ("path combining quote, dollar, backquote and double quote",
             scratch + "/m$USER`id`\"q'r/http-token",
             scratch + "/m$USER`id`\"q'r/http-token"),
            ("default tilde path",
             scratch + "/.codex-computer-use/http-token",
             HTTPStatus.defaultTokenFile),
        ]
        var commandFailures: [String] = []
        let shEnv = ["PATH": binDir + ":/usr/bin:/bin", "HOME": scratch, "USER": "selftest"]
        for (index, item) in pathCases.enumerated() {
            let parent = (item.file as NSString).deletingLastPathComponent
            try? files.createDirectory(atPath: parent, withIntermediateDirectories: true)
            let token = String(format: "%02x", index) + String(repeating: "a", count: 62)
            try? (token + "\n").write(toFile: item.file, atomically: true, encoding: .utf8)
            let command = HTTPStatus.command(url: url, tokenFile: item.arg)
            if command.contains(token) {
                commandFailures.append("\(item.label): token leaked into command")
                continue
            }
            try? files.removeItem(atPath: argsFile)
            let result = runProcess("/bin/sh", ["-c", command], environment: shEnv)
            let recorded = ((try? String(contentsOfFile: argsFile, encoding: .utf8)) ?? "")
                .split(separator: "\n", omittingEmptySubsequences: false)
                .dropLast()
                .map(String.init)
            let expected = ["mcp", "add", "--transport", "http", "--scope", "user",
                            "codex-computer-use", url, "--header", "Authorization: Bearer \(token)"]
            if result.status != 0 || !result.err.isEmpty || recorded != expected {
                commandFailures.append("\(item.label): status=\(result.status) err=\(result.err) got=\(recorded)")
            }
        }
        check("HTTP command builder quotes plain, spaced, quoted, dollar/backquote/double-quote and tilde paths for sh",
              commandFailures.isEmpty, commandFailures.joined(separator: "; "))

        // 2. `--http-command` headless entry point.
        if let binary = Bundle.main.executableURL?.resolvingSymlinksInPath().path {
            let samplePath = "/d$HOME/b`id`/q\"r/it's/http-token"
            let ok = runProcess(binary, ["--http-command", url, samplePath])
            let expectedOut = HTTPStatus.command(url: url, tokenFile: samplePath) + "\n"
            let bad0 = runProcess(binary, ["--http-command"])
            let bad1 = runProcess(binary, ["--http-command", url])
            let bad3 = runProcess(binary, ["--http-command", url, samplePath, "extra"])
            func oneUsageLine(_ result: (status: Int32, out: String, err: String)) -> Bool {
                let lines = result.err.split(separator: "\n", omittingEmptySubsequences: true)
                return result.status == 2 && result.out.isEmpty && lines.count == 1
            }
            check("--http-command prints the pure builder output and exits 2 with one usage line on wrong arg counts",
                  ok.status == 0 && ok.out == expectedOut && ok.err.isEmpty
                    && oneUsageLine(bad0) && oneUsageLine(bad1) && oneUsageLine(bad3),
                  "ok=(\(ok.status),\(ok.out),\(ok.err)) bad=(\(bad0.status),\(bad1.status),\(bad3.status))")
        }

        // 3. State row wording and tint for all four report shapes.
        let sNone = HTTPPanel.state(nil)
        let sNotInstalled = HTTPPanel.state(HTTPStatus(installed: false, loaded: false, pid: nil))
        let sNotLoaded = HTTPPanel.state(HTTPStatus(installed: true, loaded: false, pid: nil))
        let sRunning = HTTPPanel.state(HTTPStatus(installed: true, loaded: true, state: "running", pid: 4242))
        let sLoadedNoPid = HTTPPanel.state(HTTPStatus(installed: true, loaded: true, state: "spawn scheduled", pid: nil))
        let distinctTints = Theme.faint != Theme.amber && Theme.amber != Theme.green && Theme.faint != Theme.green
        check("HTTP state row wording and tint match all four report shapes",
              distinctTints
                && sNone.state == L("未安装", "Not installed") && sNone.tint == Theme.faint
                && sNotInstalled.state == L("未安装", "Not installed") && sNotInstalled.tint == Theme.faint
                && sNotLoaded.state == L("已安装，未加载", "Installed, not loaded") && sNotLoaded.tint == Theme.amber
                && sRunning.state == L("运行中 · pid 4242", "Running · pid 4242") && sRunning.tint == Theme.green
                && sLoadedNoPid.state == L("已加载，未运行（端口被占用？见 http.log）",
                                           "Loaded, not running (port in use? see http.log)")
                && sLoadedNoPid.tint == Theme.amber,
              "distinct=\(distinctTints) states=\([sNotInstalled.state, sNotLoaded.state, sRunning.state, sLoadedNoPid.state])")

        // 4. Reading the real HTTP report changes no file in the scratch HOME or state folder.
        let env = ProcessInfo.processInfo.environment
        let home = (env["HOME"]?.isEmpty == false ? env["HOME"]! : NSHomeDirectory())
        let watchedDirs = Array(Set([folder, home + "/.codex-computer-use", home + "/Library/LaunchAgents"])).sorted()
        func dirSignature(_ dirs: [String]) -> [String: [String]] {
            var out: [String: [String]] = [:]
            for dir in dirs {
                guard let names = try? files.contentsOfDirectory(atPath: dir) else { continue }
                out[dir] = names.sorted().map { name in
                    let full = dir + "/" + name
                    let attrs = try? files.attributesOfItem(atPath: full)
                    let size = (attrs?[.size] as? NSNumber)?.int64Value ?? -1
                    let mtime = (attrs?[.modificationDate] as? Date)?.timeIntervalSince1970 ?? -1
                    return "\(name):\(size):\(mtime)"
                }
            }
            return out
        }
        let beforeRead = dirSignature(watchedDirs)
        let realReport = await Engine.httpStatus()
        let afterRead = dirSignature(watchedDirs)
        check("reading the HTTP status report changes no file under the scratch HOME and state folder",
              beforeRead == afterRead
                && realReport.url.hasPrefix("http://127.0.0.1:") && realReport.url.hasSuffix("/mcp")
                && realReport.tokenFile.hasSuffix("/http-token"),
              "before=\(beforeRead) after=\(afterRead) report=\(realReport)")

        // 5. `Store.setHTTP` against a fake engine only (never a real `cua`).
        let callsFile = scratch + "/fake-cua-calls.log"
        let modeFile = scratch + "/fake-cua-mode"
        let fakeCua = scratch + "/fake-cua"
        let stdinFile = scratch + "/fake-cua-stdin"
        let fakeScript = """
            #!/bin/sh
            cat > \(Engine.quoted(stdinFile))
            printf 'argc=%d' "$#" >> \(Engine.quoted(callsFile))
            for arg in "$@"; do
              printf ' [%s]' "$arg" >> \(Engine.quoted(callsFile))
            done
            printf '\\n' >> \(Engine.quoted(callsFile))
            if [ "$(cat \(Engine.quoted(modeFile)))" = "fail" ]; then
              printf 'simulated http failure\\n' >&2
              exit 1
            fi
            printf '[codex-computer-use] installed LaunchAgent\\n' >&2
            if [ "$(cat \(Engine.quoted(modeFile)))" = "moved" ]; then
              printf '{"url":"http://127.0.0.1:48000/mcp","tokenFile":"/tmp/fake","port":48000,"bind":"127.0.0.1","tokenReplaced":true}\\n'
              exit 0
            fi
            printf '{"url":"http://127.0.0.1:47318/mcp","tokenFile":"/tmp/fake","label":"com.codex-computer-use.http","port":47318,"tokenReplaced":false}\\n'
            exit 0
            """
        try? (fakeScript + "\n").write(toFile: fakeCua, atomically: true, encoding: .utf8)
        try? files.setAttributes([.posixPermissions: 0o755], ofItemAtPath: fakeCua)
        func resetCalls(_ mode: String) {
            try? "".write(toFile: callsFile, atomically: true, encoding: .utf8)
            try? mode.write(toFile: modeFile, atomically: true, encoding: .utf8)
        }
        func readCalls() -> [String] {
            ((try? String(contentsOfFile: callsFile, encoding: .utf8)) ?? "")
                .split(separator: "\n", omittingEmptySubsequences: true)
                .map(String.init)
        }

        let keptLocator = Engine.locator
        defer { Engine.locator = keptLocator }
        Engine.locator = { EngineLocation(binary: fakeCua, source: "environment", skillFolder: nil) }
        let fakeStore = Store()
        await fakeStore.connect()
        guard fakeStore.engine?.location.binary == fakeCua else {
            check("setHTTP runs against the fake engine seam", false,
                  "engine=\(String(describing: fakeStore.engine?.location))")
            return
        }

        resetCalls("ok")
        fakeStore.commandOutput = "stale output"
        await fakeStore.setHTTP(true)
        let onCalls = readCalls()
        check("setHTTP(true) runs --install-http once and leaves commandOutput empty on success",
              onCalls == ["argc=1 [--install-http]"] && fakeStore.commandOutput.isEmpty
                && !fakeStore.commandRunning && fakeStore.http != nil,
              "calls=\(onCalls) output=\(fakeStore.commandOutput)")

        resetCalls("ok")
        await fakeStore.setHTTP(false)
        let offCalls = readCalls()
        check("setHTTP(false) runs --remove-http once and leaves commandOutput empty on success",
              offCalls == ["argc=1 [--remove-http]"] && fakeStore.commandOutput.isEmpty
                && !fakeStore.commandRunning,
              "calls=\(offCalls) output=\(fakeStore.commandOutput)")

        resetCalls("fail")
        await fakeStore.setHTTP(true)
        let failCalls = readCalls()
        check("setHTTP puts the engine's stderr in commandOutput on a non-zero exit",
              failCalls == ["argc=1 [--install-http]"]
                && fakeStore.commandOutput.trimmingCharacters(in: .whitespacesAndNewlines) == "simulated http failure"
                && !fakeStore.commandRunning,
              "calls=\(failCalls) output=\(fakeStore.commandOutput)")

        resetCalls("ok")
        fakeStore.commandRunning = true
        await fakeStore.setHTTP(true)
        await fakeStore.setHTTP(false)
        let busyCalls = readCalls()
        let stayedRunning = fakeStore.commandRunning
        fakeStore.commandRunning = false
        check("setHTTP does nothing while commandRunning is set",
              busyCalls.isEmpty && stayedRunning, "calls=\(busyCalls) stayedRunning=\(stayedRunning)")

        // Where the listener is, and its token: each one command of the engine's.
        resetCalls("ok")
        await fakeStore.setHTTP(true, port: 48_000, bind: "192.168.1.20")
        let movedCalls = readCalls()
        check("setHTTP with a place runs --install-http with that port and address, once",
              movedCalls == ["argc=5 [--install-http] [--port] [48000] [--bind] [192.168.1.20]"]
                && Store.httpArguments(on: true) == ["--install-http"]
                && Store.httpArguments(on: true, port: 1024) == ["--install-http", "--port", "1024"]
                && Store.httpArguments(on: false, port: 48_000, bind: "0.0.0.0") == ["--remove-http"],
              "calls=\(movedCalls)")

        let secret = "My-Own.Token~0123456789+abc/XYZ=="
        resetCalls("ok")
        await fakeStore.replaceHTTPToken(secret)
        let ownCalls = readCalls()
        let handed = (try? String(contentsOfFile: stdinFile, encoding: .utf8)) ?? ""
        let ownNote = fakeStore.httpNote
        check("a token of the user's own goes to the engine on its stdin and is in no argument, note or output",
              ownCalls == ["argc=1 [--set-http-token]"] && handed == secret
                && !ownCalls.joined().contains(secret) && !ownNote.isEmpty && !ownNote.contains(secret)
                && !fakeStore.httpFailed && fakeStore.commandOutput.isEmpty && !fakeStore.commandRunning,
              "calls=\(ownCalls) note=\(ownNote)")

        resetCalls("ok")
        await fakeStore.replaceHTTPToken(nil)
        let randomCalls = readCalls()
        let nothingHanded = ((try? String(contentsOfFile: stdinFile, encoding: .utf8)) ?? "?").isEmpty
        check("a new random token is asked for with --new-http-token and nothing on stdin",
              randomCalls == ["argc=1 [--new-http-token]"] && nothingHanded && !fakeStore.httpFailed,
              "calls=\(randomCalls)")

        resetCalls("fail")
        await fakeStore.replaceHTTPToken(secret)
        check("what the engine says when it refuses is shown in the panel, without the token",
              fakeStore.httpFailed && fakeStore.httpNote == "simulated http failure" && !fakeStore.httpNote.contains(secret),
              "note=\(fakeStore.httpNote)")
        resetCalls("ok")
        await fakeStore.setHTTP(true)
        check("the panel's note is cleared by the next thing that works",
              !fakeStore.httpFailed && fakeStore.httpNote.isEmpty, "note=\(fakeStore.httpNote)")
        resetCalls("moved")
        await fakeStore.setHTTP(true, port: 48_000)
        let movedNote = fakeStore.httpNote
        resetCalls("ok")
        await fakeStore.setHTTP(true, port: 48_000)
        check("when the engine says a move replaced the token, the panel says so; when it kept the token, it says nothing",
              !movedNote.isEmpty && !fakeStore.httpFailed && fakeStore.httpNote.isEmpty && fakeStore.commandOutput.isEmpty,
              "moved=\(movedNote) kept=\(fakeStore.httpNote)")

        let long = String(repeating: "a", count: 257)
        check("a typed token and a typed address are judged by the engine's rules, in words without the token",
              HTTPStatus.tokenProblem(secret) == nil && HTTPStatus.tokenProblem(String(repeating: "a", count: 16)) == nil
                && HTTPStatus.tokenProblem("short") != nil && HTTPStatus.tokenProblem(long) != nil
                && HTTPStatus.tokenProblem("has a space in it 12") != nil
                && HTTPStatus.tokenProblem("short") != HTTPStatus.tokenProblem("has a space in it 12")
                && !(HTTPStatus.tokenProblem("has a space in it 12") ?? "").contains("has a space")
                && HTTPStatus.bindProblem("127.0.0.1") == nil && HTTPStatus.bindProblem("0.0.0.0") == nil
                && HTTPStatus.bindProblem("localhost") != nil && HTTPStatus.bindProblem("::1") != nil
                && HTTPStatus.bindProblem("") != nil)
        let reachHere = HTTPPanel.reach("127.0.0.1"), reachWide = HTTPPanel.reach("0.0.0.0")
        let reachLan = HTTPPanel.reach("192.168.1.20"), reachBad = HTTPPanel.reach("localhost")
        let reported = HTTPStatus(["installed": true, "bind": "0.0.0.0", "port": 48_000,
                                   "url": "http://127.0.0.1:48000/mcp"])
        check("the panel says who can reach the listener: this Mac alone, other devices too, or that the address is wrong",
              reachHere.tint == Theme.muted && reachWide.tint == Theme.amber && reachLan.tint == Theme.amber
                && reachBad.tint == Theme.red && reachWide.text == reachLan.text && reachHere.text != reachWide.text
                && reported.bind == "0.0.0.0" && reported.exposed && !HTTPStatus().exposed
                && HTTPStatus(["bind": "nonsense"]).bind == "127.0.0.1",
              "\(reachHere.text) | \(reachWide.text) | \(reachBad.text)")

        // A report asked for before the switch is thrown and answered after it is of
        // the listener as it was.
        final class Asked: @unchecked Sendable {
            private let lock = NSLock()
            private var count = 0
            func next() -> Int {
                lock.lock()
                defer { lock.unlock() }
                count += 1
                return count
            }
        }
        let asked = Asked()
        let keptReader = Engine.httpStatusReader
        Engine.httpStatusReader = {
            guard asked.next() == 1 else {
                return HTTPStatus(installed: true, loaded: true, state: "running", pid: 7)
            }
            Thread.sleep(forTimeInterval: 0.8)
            return HTTPStatus(installed: false)
        }
        resetCalls("ok")
        let poll = Task { await fakeStore.reloadHTTP() }
        try? await Task.sleep(for: .milliseconds(200))
        await fakeStore.setHTTP(true)
        await poll.value
        check("a report asked for before the switch was thrown and answered after it does not undo the switch",
              fakeStore.http?.installed == true && fakeStore.http?.pid == 7 && !fakeStore.commandRunning,
              "\(String(describing: fakeStore.http))")
        Engine.httpStatusReader = keptReader

        resetCalls("ok")
        Engine.locator = { throw ConsoleEngineError.notFound }
        let missingStore = Store()
        await missingStore.connect()
        await missingStore.setHTTP(true)
        await missingStore.setHTTP(false)
        let missingCalls = readCalls()
        check("setHTTP does nothing when no engine is located",
              missingStore.engine == nil && missingCalls.isEmpty && !missingStore.commandRunning,
              "calls=\(missingCalls)")
        Engine.locator = keptLocator
    }

    private static func policyFile(_ store: Store) -> [String: Any] {
        (try? JSONSerialization.jsonObject(
            with: Data(contentsOf: URL(fileURLWithPath: store.policyPath)))) as? [String: Any] ?? [:]
    }

    nonisolated static func snapshot(into folder: String) -> Never {
        Task { @MainActor in
            await runSnapshot(into: folder)
            exit(0)
        }
        MainActor.assumeIsolated {
            let application = NSApplication.shared
            application.setActivationPolicy(.accessory)
            // `--light` / `--dark` draw in that appearance instead of the system's.
            if CommandLine.arguments.contains("--light") {
                application.appearance = NSAppearance(named: .aqua)
            } else if CommandLine.arguments.contains("--dark") {
                application.appearance = NSAppearance(named: .darkAqua)
            }
            application.run()
        }
        exit(1)
    }

    /// Draw every page into `folder` as it looks with the current state.
    ///
    /// The pages are drawn off screen from their layers, so nothing appears on the
    /// display and no screen recording permission is involved. Window chrome (title
    /// bar, toolbar) is not part of the picture.
    static func runSnapshot(into folder: String) async {
        // Nothing is behind an off-screen window, so the pictures show the window as
        // it is with transparency reduced: the same layout on a plain ground.
        Theme.flatBackdrop = true
        // How the person drawing them has the app arranged is not part of the pictures.
        let pictures = "com.codex-computer-use.console.pictures"
        UserDefaults.standard.removePersistentDomain(forName: pictures)
        Preferences.store = UserDefaults(suiteName: pictures) ?? .standard
        defer { UserDefaults.standard.removePersistentDomain(forName: pictures) }
        let store = Store()
        store.installedApps = AppCatalog.scan(excluding: Store.bundleID)
        await store.connect()
        store.reloadAudit()
        store.reloadScreenshots()
        try? FileManager.default.createDirectory(atPath: folder, withIntermediateDirectories: true)
        await store.reloadRuntime()
        // For the pictures only, show the HTTP panel in its "on, running" shape with
        // all four rows populated; the self-test always reads the real report.
        let sampleHTTP = HTTPStatus(
            installed: true, loaded: true, state: "running", pid: 4242, port: HTTP.defaultPort,
            url: HTTPStatus.defaultURL,
            tokenFile: (store.http?.tokenFile).flatMap { $0.isEmpty ? nil : $0 } ?? HTTPStatus.defaultTokenFile,
            tokenPresent: true)
        let keptHTTPReader = Engine.httpStatusReader
        Engine.httpStatusReader = { sampleHTTP }
        defer { Engine.httpStatusReader = keptHTTPReader }
        store.http = sampleHTTP
        let size = NSSize(width: 1100, height: 740)
        func window(_ page: Page) -> some View {
            store.page = page
            return RootView()
        }
        func whole(_ page: Page) -> some View {
            PageArea(page: page).background(Theme.pageShade).background(Theme.ground)
        }
        for page in Page.allCases {
            await draw(window(page), store, size, "\(folder)/\(page.rawValue).png")
        }
        // The same window with the sidebar collapsed to its rail.
        Preferences.store.set(true, forKey: Preferences.sidebarCollapsed)
        await draw(window(.permissions), store, size, "\(folder)/sidebar-collapsed.png")
        Preferences.store.set(false, forKey: Preferences.sidebarCollapsed)
        // Pages that are longer than the window, drawn whole.
        Preferences.store.set(true, forKey: PiP.enabled)
        for (page, height) in [(Page.overview, 820.0), (.permissions, 1380), (.sites, 1180),
                               (.guide, 1700), (.status, 1400), (.http, 760), (.settings, 1040)] {
            await draw(whole(page), store, NSSize(width: 896, height: height),
                       "\(folder)/\(page.rawValue)-full.png")
        }
        Preferences.store.set(false, forKey: PiP.enabled)
        store.pip.refresh()
        // A window wider than the column: every page keeps the same one, in the middle.
        for page in [Page.sites, .activity, .screenshots] {
            await draw(window(page), store, NSSize(width: 1500, height: 740), "\(folder)/\(page.rawValue)-wide.png")
        }
        // The floating picture, with one of this app's pages standing in for the
        // window it would show: no screen is captured to draw it.
        let stage = NSSize(width: 896, height: 560)
        let (behind, page) = mount(whole(.sites), store, stage)
        try? await Task.sleep(for: .milliseconds(1200))
        let model = PiPModel()
        model.name = "TextEdit"
        model.icon = NSWorkspace.shared.icon(forFile: "/System/Applications/TextEdit.app")
        model.tool = "click"
        model.aspect = stage.width / stage.height
        model.video.contents = picture(page, stage, scale: 1)?.cgImage
        behind.orderOut(nil)
        // Without its shadow: that is another window, and a masked layer does not come
        // out in a picture drawn off screen. `--pip-look` shows it on the real panel.
        await draw(PiPView(model: model).padding(16), store,
                   PiP.panelSize(width: PiP.defaultWidth, aspect: model.aspect).padded(16), "\(folder)/pip.png")
        // The runtime page with a list from the feed and a download under way. The
        // list is made up: a picture must not depend on the network.
        store.releases = [("26.1120.50957", "30866", 662_370_089), ("26.1117.41037", "29803", 723_517_440),
                          ("26.1111.71704", "29030", 835_715_072)].compactMap { version, build, bytes in
            Release(["version": version, "build": build, "bytes": bytes,
                     "published": 1_795_553_702.0, "verified": false])
        }
        store.feedChecked = true
        var job = RuntimeJob(title: L("安装 Codex 26.1120.50957 的运行时", "Installing the runtime of Codex 26.1120.50957"))
        for line in ["reading https://persistent.oaistatic.com/codex-app-prod/appcast.xml",
                     "build 26.1120.50957 (30866), published Tue, 24 Nov 2026, 632 MB",
                     "downloading ChatGPT-darwin-arm64-26.1120.50957.zip (632 MB)",
                     "   41.7%     263 MB    5.2 MB/s"] {
            job.take(line)
        }
        store.job = job
        await draw(whole(.runtime), store, NSSize(width: 896, height: 960),
                   "\(folder)/runtime-full.png")
        store.job = nil
        // The sheet that adds apps, and a page with an edit waiting to be saved.
        await draw(AppPicker(title: L("允许的应用", "Allowed Apps"), listed: store.draft.allow) { _ in },
                   store, NSSize(width: 520, height: 520), "\(folder)/picker.png")
        store.draft.mode = "open"
        store.saveError = nil
        await draw(whole(.permissions), store, NSSize(width: 896, height: 520),
                   "\(folder)/unsaved.png")
        store.revert()
        // The approval dialog, for an app that gets a risk hint and for a site.
        var asked = PromptRequest()
        asked.name = "Terminal"
        asked.identifier = "com.apple.Terminal"
        asked.path = "/System/Applications/Utilities/Terminal.app"
        await drawPrompt(asked, store, "\(folder)/prompt-app.png")
        asked = PromptRequest()
        asked.kind = "write"
        asked.host = "github.com"
        asked.minutes = 120
        await drawPrompt(asked, store, "\(folder)/prompt-site.png")
        // The window that floats beside System Settings. A stand-in takes the place of
        // what is not installed where the pictures are drawn.
        let helper = GrantView(pane: .screenRecording, apps: [
            Grant.service(store.runtime, name: store.serviceName)
                ?? Grant.Candidate(path: "/System/Applications/TextEdit.app", name: store.serviceName,
                                   purpose: Grant.servicePurpose),
            Grant.console() ?? Grant.Candidate(path: "/System/Applications/Utilities/Console.app", name: "CUA Console",
                                               purpose: Grant.consolePurpose),
        ]) {}
        await draw(helper, store, NSSize(width: Grant.width, height: NSHostingView(rootView: helper).fittingSize.height),
                   "\(folder)/grant.png")
    }

    private static func drawPrompt(_ request: PromptRequest, _ store: Store, _ path: String) async {
        let model = PromptModel(request: request) { _ in }
        model.arm()
        let view = PromptView(model: model)
        let height = NSHostingView(rootView: view).fittingSize.height
        await draw(view, store, NSSize(width: 440, height: height), path)
    }

    private static func draw<Content: View>(_ content: Content, _ store: Store, _ size: NSSize,
                                            _ path: String) async {
        let (window, hosting) = mount(content, store, size)
        try? await Task.sleep(for: .milliseconds(1200))
        capture(hosting, size, path)
        window.orderOut(nil)
    }

    /// A view in a window that is nowhere on the display.
    private static func mount<Content: View>(_ content: Content, _ store: Store,
                                             _ size: NSSize) -> (NSWindow, NSView) {
        let view = content
            .environment(store)
            .frame(width: size.width, height: size.height)
            .background(Theme.ground)
        let hosting = NSHostingView(rootView: view)
        hosting.wantsLayer = true
        let window = NSWindow(contentRect: NSRect(origin: NSPoint(x: -3000, y: -3000), size: size),
                              styleMask: [.titled], backing: .buffered, defer: false)
        window.contentView = hosting
        window.orderBack(nil)
        return (window, hosting)
    }

    /// The view as its layers stand right now, written as a PNG.
    private static func capture(_ hosting: NSView, _ size: NSSize, _ path: String) {
        guard let bitmap = picture(hosting, size, scale: 2) else { return }
        try? bitmap.representation(using: .png, properties: [:])?
            .write(to: URL(fileURLWithPath: path))
        print("wrote \(path)")
    }

    private static func picture(_ hosting: NSView, _ size: NSSize, scale: CGFloat) -> NSBitmapImageRep? {
        hosting.layoutSubtreeIfNeeded()
        guard let bitmap = NSBitmapImageRep(
            bitmapDataPlanes: nil, pixelsWide: Int(size.width * scale), pixelsHigh: Int(size.height * scale),
            bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
            colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0),
              let context = NSGraphicsContext(bitmapImageRep: bitmap) else { return nil }
        bitmap.size = size
        let drawing = context.cgContext
        drawing.scaleBy(x: scale, y: scale)
        if hosting.isFlipped {
            drawing.translateBy(x: 0, y: size.height)
            drawing.scaleBy(x: 1, y: -1)
        }
        hosting.layer?.render(in: drawing)
        return bitmap
    }

    nonisolated static func motion(into folder: String) -> Never {
        Task { @MainActor in
            let wrong = await runMotion(into: folder)
            wrong.forEach { print("WRONG: \($0)") }
            exit(wrong.isEmpty ? 0 : 1)
        }
        MainActor.assumeIsolated {
            let application = NSApplication.shared
            application.setActivationPolicy(.accessory)
            application.run()
        }
        exit(1)
    }

    /// The sidebar folding and unfolding, a frame every few hundredths of a second:
    /// the way to see that it moves and does not jump, without a screen recording.
    /// Frames are named by the milliseconds since the setting changed. What comes
    /// back is what the frames of the settings page measured wrong.
    static func runMotion(into folder: String) async -> [String] {
        Theme.flatBackdrop = true
        let pictures = "com.codex-computer-use.console.pictures"
        UserDefaults.standard.removePersistentDomain(forName: pictures)
        Preferences.store = UserDefaults(suiteName: pictures) ?? .standard
        defer { UserDefaults.standard.removePersistentDomain(forName: pictures) }
        let store = Store()
        await store.connect()
        store.page = .permissions
        try? FileManager.default.createDirectory(atPath: folder, withIntermediateDirectories: true)
        // The left part of the window is all that moves; small frames are quick to
        // take, so several fall inside the third of a second the motion lasts.
        let size = NSSize(width: 1100, height: 740)
        let (window, hosting) = mount(RootView(), store, size)
        try? await Task.sleep(for: .milliseconds(1200))
        for (name, collapsed) in [("fold", true), ("unfold", false)] {
            var frames: [(Int, NSBitmapImageRep)] = []
            let began = Date()
            Preferences.store.set(collapsed, forKey: Preferences.sidebarCollapsed)
            while Date().timeIntervalSince(began) < 0.6 {
                try? await Task.sleep(for: .milliseconds(16))
                if let frame = picture(hosting, size, scale: 0.5) {
                    frames.append((Int(Date().timeIntervalSince(began) * 1000), frame))
                }
            }
            for (at, frame) in frames {
                try? frame.representation(using: .png, properties: [:])?
                    .write(to: URL(fileURLWithPath: String(format: "%@/%@-%03d.png", folder, name, at)))
            }
            print("\(name): \(frames.count) frames at \(frames.map { $0.0 }) ms")
            try? await Task.sleep(for: .milliseconds(400))
        }
        // The same for what else moves: one page for another, a choice gliding to the
        // next segment while the save bar comes up, and the bar saying "saved" and
        // leaving. The save is a real one, into the state folder this was started with.
        func record(_ name: String, for time: TimeInterval, every pause: Int = 16, _ change: () async -> Void) async {
            var frames: [(Int, NSBitmapImageRep)] = []
            let began = Date()
            await change()
            while Date().timeIntervalSince(began) < time {
                try? await Task.sleep(for: .milliseconds(pause))
                if let frame = picture(hosting, size, scale: 0.5) {
                    frames.append((Int(Date().timeIntervalSince(began) * 1000), frame))
                }
            }
            for (at, frame) in frames {
                try? frame.representation(using: .png, properties: [:])?
                    .write(to: URL(fileURLWithPath: String(format: "%@/%@-%04d.png", folder, name, at)))
            }
            print("\(name): \(frames.count) frames at \(frames.map { $0.0 }) ms")
            try? await Task.sleep(for: .milliseconds(500))
        }
        await record("turn", for: 0.45) { store.page = .sites }
        await record("back", for: 0.45) { store.page = .permissions }
        let other = store.draft.mode == "ask" ? "allowlist" : "ask"
        await record("edit", for: 0.7) { store.draft.mode = other }
        await record("save", for: Motion.savedFor + 0.9, every: 60) { await store.save() }
        store.draft.mode = store.draft.mode == "ask" ? "allowlist" : "ask"
        try? await Task.sleep(for: .milliseconds(Int((Motion.savedFor + 0.6) * 1000)))
        await record("revert", for: 0.7) { store.revert() }
        window.orderOut(nil)
        return await runMotionSettings(store, into: folder)
    }

    /// The settings page, where what folds the sidebar is on the page that moves for
    /// it, and where the look is chosen. Whole frames, and for each change a number
    /// that a wrong one gives away: how far the control that was pressed strays from
    /// where it stands (the right of the page does not move for the sidebar, so
    /// nothing in it may), and how bright the window is from frame to frame (one look
    /// fading into the other passes through what is between them).
    private static func runMotionSettings(_ store: Store, into folder: String) async -> [String] {
        store.page = .settings
        let size = NSSize(width: 1100, height: 1060)
        let (window, hosting) = mount(RootView(), store, size)
        defer { window.orderOut(nil) }
        // Whatever the system's look is, the first change of look below is one.
        Preferences.store.set(Preferences.Appearance.light.rawValue, forKey: Preferences.appearance)
        Preferences.applyAppearance()
        try? await Task.sleep(for: .milliseconds(1500))
        let changes: [(String, String, Any)] = [
            ("settings-fold", Preferences.sidebarCollapsed, true),
            ("settings-unfold", Preferences.sidebarCollapsed, false),
            ("settings-dark", Preferences.appearance, Preferences.Appearance.dark.rawValue),
            ("settings-light", Preferences.appearance, Preferences.Appearance.light.rawValue),
        ]
        var wrong: [String] = []
        for (name, key, value) in changes {
            guard let before = picture(hosting, size, scale: 1) else { continue }
            // Pixel for pixel, as the window's own display has it: what is laid over
            // the window when its look changes is compared with the window at that size.
            let folding = key == Preferences.sidebarCollapsed
            let sharp = folding ? nil : picture(hosting, size, scale: 2)
            var covered: NSBitmapImageRep?
            var frames: [(Int, NSBitmapImageRep)] = []
            let began = Date()
            Preferences.store.set(value, forKey: key)
            while Date().timeIntervalSince(began) < 0.7 {
                try? await Task.sleep(for: .milliseconds(16))
                if !folding, covered == nil { covered = picture(hosting, size, scale: 2) }
                if let frame = picture(hosting, size, scale: 1) {
                    frames.append((Int(Date().timeIntervalSince(began) * 1000), frame))
                }
            }
            try? await Task.sleep(for: .milliseconds(500))
            guard let after = picture(hosting, size, scale: 1) else { continue }
            for (at, frame) in frames {
                try? frame.representation(using: .png, properties: [:])?
                    .write(to: URL(fileURLWithPath: String(format: "%@/%@-%04d.png", folder, name, at)))
            }
            let measured: String
            if folding {
                let right = Int(size.width) - 220
                if let home = moved(before, after, from: right) {
                    let stray = frames.compactMap { differing($0.1, after, from: right, rows: home.rows) }
                        .map { max(home.columns.lowerBound - $0.lowerBound, $0.upperBound - home.columns.upperBound, 0) }
                        .max() ?? 0
                    measured = "the control is \(home.columns.count) pt wide and strays \(stray) pt"
                    // A point is the page settling; the labels going their own way were tens.
                    if stray > 2 { wrong.append("\(name): the control strays \(stray) pt from where it stands") }
                } else {
                    measured = "the control did not change"
                    wrong.append("\(name): the control that folds the sidebar did not change")
                }
            } else {
                let (from, to) = (brightness(before), brightness(after))
                let steps = frames.map { brightness($0.1) }
                let between = steps.filter { min(from, to) + 0.1 < $0 && $0 < max(from, to) - 0.1 }.count
                // At first the window is covered by the picture of itself as it was,
                // which has yet to fade: it has to be that window, text, colours and all.
                let off = sharp.flatMap { was in covered.map { apart(was, $0) } } ?? 1
                measured = String(format: "the picture is off the window in %.2f%% of it; brightness ", off * 100)
                    + ([from] + steps + [to]).map { String(format: "%.2f", $0) }.joined(separator: " ")
                if abs(from - to) < 0.3 { wrong.append("\(name): the look did not change") }
                if between < 2 { wrong.append("\(name): the look changed with nothing in between") }
                if off > 0.005 { wrong.append("\(name): the fade does not start from the window as it was") }
            }
            print("\(name): \(frames.count) frames at \(frames.map { $0.0 }) ms; \(measured)")
        }
        return wrong
    }

    /// The columns, from `left` on and in `rows`, in which two pictures of one size differ.
    private static func differing(_ one: NSBitmapImageRep, _ other: NSBitmapImageRep, from left: Int,
                                  rows: ClosedRange<Int>) -> ClosedRange<Int>? {
        guard let a = one.bitmapData, let b = other.bitmapData, one.pixelsWide == other.pixelsWide,
              one.pixelsHigh == other.pixelsHigh, one.bytesPerRow == other.bytesPerRow else { return nil }
        var (low, high) = (Int.max, Int.min)
        for y in rows.clamped(to: 0...(one.pixelsHigh - 1)) {
            for x in max(left, 0)..<one.pixelsWide {
                let at = y * one.bytesPerRow + x * 4
                let apart = abs(Int(a[at]) - Int(b[at])) + abs(Int(a[at + 1]) - Int(b[at + 1]))
                    + abs(Int(a[at + 2]) - Int(b[at + 2]))
                if apart > 36 { (low, high) = (min(low, x), max(high, x)) }
            }
        }
        return low <= high ? low...high : nil
    }

    /// Where a control stands that looks different in two pictures: the rows in which
    /// a good many columns differ (a thumb that went elsewhere; a row that is a pixel
    /// off differs at a few edges), and the columns that differ in them.
    private static func moved(_ one: NSBitmapImageRep, _ other: NSBitmapImageRep,
                              from left: Int) -> (columns: ClosedRange<Int>, rows: ClosedRange<Int>)? {
        var rows: [Int] = [], columns: ClosedRange<Int>?
        for y in 0..<one.pixelsHigh {
            guard let a = one.bitmapData, let b = other.bitmapData, one.bytesPerRow == other.bytesPerRow,
                  y < other.pixelsHigh, one.pixelsWide == other.pixelsWide else { return nil }
            let differs = (max(left, 0)..<one.pixelsWide).filter { x in
                let at = y * one.bytesPerRow + x * 4
                return abs(Int(a[at]) - Int(b[at])) + abs(Int(a[at + 1]) - Int(b[at + 1]))
                    + abs(Int(a[at + 2]) - Int(b[at + 2])) > 36
            }
            guard differs.count >= 20, let first = differs.first, let last = differs.last else { continue }
            rows.append(y)
            columns = min(columns?.lowerBound ?? first, first)...max(columns?.upperBound ?? last, last)
        }
        guard let columns, let top = rows.first, let bottom = rows.last else { return nil }
        return (columns, top...bottom)
    }

    /// The share of two pictures of one size in which they differ.
    private static func apart(_ one: NSBitmapImageRep, _ other: NSBitmapImageRep) -> Double {
        guard let a = one.bitmapData, let b = other.bitmapData, one.pixelsWide == other.pixelsWide,
              one.pixelsHigh == other.pixelsHigh, one.bytesPerRow == other.bytesPerRow else { return 1 }
        var differing = 0
        for y in 0..<one.pixelsHigh {
            for x in 0..<one.pixelsWide {
                let at = y * one.bytesPerRow + x * 4
                if abs(Int(a[at]) - Int(b[at])) + abs(Int(a[at + 1]) - Int(b[at + 1]))
                    + abs(Int(a[at + 2]) - Int(b[at + 2])) > 36 { differing += 1 }
            }
        }
        return Double(differing) / Double(max(one.pixelsWide * one.pixelsHigh, 1))
    }

    /// How bright a picture is on the whole, black 0 and white 1.
    private static func brightness(_ picture: NSBitmapImageRep) -> Double {
        guard let data = picture.bitmapData else { return 0 }
        var sum = 0, count = 0
        for y in stride(from: 0, to: picture.pixelsHigh, by: 4) {
            for x in stride(from: 0, to: picture.pixelsWide, by: 4) {
                let at = y * picture.bytesPerRow + x * 4
                sum += Int(data[at]) + Int(data[at + 1]) + Int(data[at + 2])
                count += 3
            }
        }
        return count == 0 ? 0 : Double(sum) / Double(count) / 255
    }
}

private extension NSSize {
    func padded(_ margin: CGFloat) -> NSSize { NSSize(width: width + 2 * margin, height: height + 2 * margin) }
}

/// Where a real window has its close, minimise and zoom buttons. An off-screen window
/// has none, and what sits beside them cannot be judged without them; the places are
/// the ones measured in a screenshot of the real window.
struct WindowButtonsStandIn: View {
    var body: some View {
        HStack(spacing: 7) {
            ForEach([Color(red: 1.0, green: 0.37, blue: 0.34), Color(red: 1.0, green: 0.74, blue: 0.18),
                     Color(red: 0.16, green: 0.78, blue: 0.25)], id: \.self) { colour in
                Circle().fill(colour).frame(width: 12, height: 12)
            }
        }
        .padding(.leading, 9)
        .padding(.top, 7.5)
        .allowsHitTesting(false)
    }
}
