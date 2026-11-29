import AppKit
import SwiftUI

/// Two ways to run without a person: a check of the engine round trip, and pictures
/// of every page. Both are for the build's own verification.
@MainActor
enum Headless {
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
            print("      engine: \(cli.location.script) (\(cli.location.source)), v\(store.engineVersion)")
        } else {
            print("      engine: in-process CUAEngine (no cua.py), v\(store.engineVersion)")
        }

        store.draft.mode = "ask"
        store.draft.allow = ["com.apple.TextEdit"]
        store.draft.browserRead = ["github.com"]
        store.draft.browserOff = true
        store.draft.approvalsMinutes = 45
        await store.save()
        check("a draft is saved", store.saveError == nil && !store.unsaved, store.saveError ?? "still unsaved")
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
        store.revert()
        check("revert goes back to what the file holds", store.draft.mode == "ask" && !store.unsaved)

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
        check("paths are quoted for a shell", Engine.quoted("/a/b.py") == "/a/b.py"
              && Engine.quoted("/Applications/CUA Console.app/x") == "'/Applications/CUA Console.app/x'")
        checkPictureInPicture(in: store.statePath, check)
        checkDockIcon(check)

        // Manage operations work without Python or cua.py; only the CLI error is set.
        let keptLocator = Engine.locator
        defer { Engine.locator = keptLocator }
        Engine.locator = { throw ConsoleEngineError.noPython }
        let noPython = Store()
        await noPython.connect()
        check("manage operations work when Python is missing",
              noPython.engine == nil && noPython.cliError == ConsoleEngineError.noPython.localizedDescription
                && noPython.startupError == nil && !noPython.engineVersion.isEmpty
                && noPython.status["policyMode"] as? String == "ask" && noPython.runtime != nil,
              "cliError=\(noPython.cliError ?? "nil") startupError=\(noPython.startupError ?? "nil")")
        noPython.draft.screenshotsKeep = 12
        await noPython.save()
        check("policy edits save without Python",
              noPython.saveError == nil && !noPython.unsaved
                && (Self.policyFile(noPython)["screenshots_keep"] as? Int) == 12,
              noPython.saveError ?? "still unsaved")
        Engine.locator = { throw ConsoleEngineError.notFound }
        let noEngine = Store()
        await noEngine.connect()
        check("manage operations work when cua.py is missing",
              noEngine.engine == nil && noEngine.cliError == ConsoleEngineError.notFound.localizedDescription
                && noEngine.startupError == nil && noEngine.status["policyMode"] as? String == "ask",
              noEngine.cliError ?? "nil")
        Engine.locator = keptLocator

        check("the console neither writes nor changes the codex wrapper in the state folder",
              FileManager.default.contents(atPath: wrapper) == wrapperBefore, wrapper)

        print(failed.isEmpty ? "selftest passed" : "selftest FAILED: \(failed)")
        return failed.isEmpty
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
        let size = NSSize(width: 1100, height: 740)
        func window(_ page: Page) -> some View {
            store.page = page
            return RootView()
        }
        func whole(_ page: Page) -> some View {
            PageView(page: page).background(Theme.pageShade).background(Theme.ground)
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
                               (.guide, 1560), (.status, 1300), (.settings, 1040)] {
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
            await runMotion(into: folder)
            exit(0)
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
    /// Frames are named by the milliseconds since the setting changed.
    static func runMotion(into folder: String) async {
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
        window.orderOut(nil)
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
