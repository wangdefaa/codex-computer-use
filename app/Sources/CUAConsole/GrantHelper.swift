import AppKit
import SwiftUI

/// Giving a permission in System Settings, with the app to give it to at hand: the
/// pane opens, and a small window floats beside it whose rows can be dragged into
/// the list there. Nothing is granted from here: the list is the system's, and
/// what is dragged is the app as a file, as from Finder.
enum Grant {
    enum Pane: String {
        case accessibility = "Privacy_Accessibility"
        case screenRecording = "Privacy_ScreenCapture"

        var address: String { "x-apple.systempreferences:com.apple.preference.security?\(rawValue)" }

        var title: String {
            switch self {
            case .accessibility: return L("辅助功能", "Accessibility")
            case .screenRecording: return L("屏幕录制", "Screen Recording")
            }
        }
    }

    /// An app to drag into a list: where it is, and what it wants the permission for.
    struct Candidate: Equatable, Identifiable {
        var path: String
        var name: String
        var purpose: String
        var id: String { path }
    }

    static let settingsBundleID = "com.apple.systempreferences"
    static let width: CGFloat = 300
    static let iconSide: CGFloat = 44
    static let rowInset: CGFloat = 8
    static var servicePurpose: String { L("读窗口、操作应用", "Reads windows and drives apps") }
    static var consolePurpose: String { L("画中画用", "For picture in picture") }

    /// The Computer Use service, when its runtime is installed.
    static func service(_ runtime: RuntimeInfo?, name: String) -> Candidate? {
        guard let path = runtime?.servicePath, !path.isEmpty else { return nil }
        return Candidate(path: path, name: name, purpose: servicePurpose)
    }

    /// This app, when it runs from its bundle: a development build has nothing to drag.
    static func console(bundle: String = Bundle.main.bundlePath) -> Candidate? {
        guard bundle.hasSuffix(".app") else { return nil }
        return Candidate(path: bundle, name: "CUA Console", purpose: consolePurpose)
    }

    /// What there is to show of `apps`: those that are on disk, each once, in order.
    static func listed(_ apps: [Candidate?],
                       exists: (String) -> Bool = { FileManager.default.fileExists(atPath: $0) }) -> [Candidate] {
        var seen = Set<String>()
        return apps.compactMap { $0 }.filter { exists($0.path) && seen.insert($0.path).inserted }
    }

    /// What a drag carries: the app as a file.
    static func dragged(_ path: String) -> NSURL { NSURL(fileURLWithPath: path) }

    /// A rectangle of the window server's (origin at the main display's top left) as
    /// AppKit has it (origin at that display's bottom left).
    static func cocoa(_ bounds: CGRect, mainHeight: CGFloat) -> NSRect {
        NSRect(x: bounds.minX, y: mainHeight - bounds.maxY, width: bounds.width, height: bounds.height)
    }

    /// Where the helper goes: beside the Settings window, level with its top, on the
    /// right when there is room and else on the left; with room on neither side, at
    /// the screen's right edge. Inside the screen in every case.
    static func frame(size: NSSize, beside settings: NSRect, in visible: NSRect, gap: CGFloat = 12) -> NSRect {
        var origin = NSPoint(x: settings.maxX + gap, y: settings.maxY - size.height)
        if origin.x + size.width > visible.maxX {
            let left = settings.minX - gap - size.width
            origin.x = left >= visible.minX ? left : visible.maxX - size.width
        }
        return PiP.fitted(NSRect(origin: origin, size: size), into: visible)
    }

    // MARK: the window

    @MainActor private static var panel: NSPanel?
    @MainActor private static var following: Task<Void, Never>?
    @MainActor private static var settingsGone: NSObjectProtocol?

    /// Open the pane, and show the apps of `apps` that are there to be dragged into it.
    @MainActor static func open(_ pane: Pane, for apps: [Candidate?]) {
        if let url = URL(string: pane.address) { NSWorkspace.shared.open(url) }
        let apps = listed(apps)
        guard !apps.isEmpty else { return close() }
        show(pane, apps)
    }

    @MainActor static func close() {
        following?.cancel()
        following = nil
        panel?.orderOut(nil)
    }

    /// The window with those apps in it, not yet on screen.
    @MainActor static func prepare(_ pane: Pane, _ apps: [Candidate]) -> NSPanel {
        let panel = self.panel ?? makePanel()
        self.panel = panel
        // The window is not the active app's: its button answers the first click all the same.
        let hosting = FirstClickHost(rootView: GrantView(pane: pane, apps: apps) { Grant.close() })
        panel.contentView = hosting
        panel.setContentSize(hosting.fittingSize)
        return panel
    }

    @MainActor private static func show(_ pane: Pane, _ apps: [Candidate]) {
        let panel = prepare(pane, apps)
        // Until the Settings window is found: the top right of the screen the pointer is on.
        let mouse = NSEvent.mouseLocation
        let screen = NSScreen.screens.first { NSMouseInRect(mouse, $0.frame, false) } ?? NSScreen.main
        if let visible = screen?.visibleFrame {
            panel.setFrameOrigin(NSPoint(x: visible.maxX - panel.frame.width - 24,
                                         y: visible.maxY - panel.frame.height - 24))
        }
        panel.orderFrontRegardless()
        follow(panel)
        guard settingsGone == nil else { return }
        // Nothing to drag into once Settings has quit.
        settingsGone = NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.didTerminateApplicationNotification, object: nil, queue: .main) { note in
            let quit = (note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication)?.bundleIdentifier
            guard quit == settingsBundleID else { return }
            MainActor.assumeIsolated { close() }
        }
    }

    /// Above other apps' windows and taking no focus from them: Settings stays the
    /// app in front while something is dragged out of this one. No title bar buttons:
    /// the window's own "Done" closes it.
    @MainActor private static func makePanel() -> NSPanel {
        let panel = NSPanel(contentRect: NSRect(x: 0, y: 0, width: width, height: 160),
                            styleMask: [.titled, .fullSizeContentView, .nonactivatingPanel],
                            backing: .buffered, defer: false)
        panel.title = L("授予系统权限", "Grant a Permission")
        panel.titleVisibility = .hidden
        panel.titlebarAppearsTransparent = true
        panel.isMovableByWindowBackground = true
        panel.isReleasedWhenClosed = false
        panel.isFloatingPanel = true
        panel.level = .floating
        panel.hidesOnDeactivate = false
        panel.becomesKeyOnlyIfNeeded = true
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        panel.isExcludedFromWindowsMenu = true
        return panel
    }

    /// Settings takes a moment to put its window up, and may move it as the pane
    /// loads: for four seconds, keep beside it.
    @MainActor private static func follow(_ panel: NSPanel) {
        following?.cancel()
        following = Task { @MainActor in
            var beside: NSRect?
            for _ in 0..<16 {
                try? await Task.sleep(for: .milliseconds(250))
                guard !Task.isCancelled, panel.isVisible else { return }
                guard let settings = settingsWindow(), settings != beside,
                      let visible = screen(of: settings)?.visibleFrame else { continue }
                beside = settings
                panel.setFrame(frame(size: panel.frame.size, beside: settings, in: visible),
                               display: true, animate: true)
            }
        }
    }

    /// The Settings window in front, in AppKit's coordinates. Owner and bounds of a
    /// window are given to any process; no permission is involved.
    @MainActor private static func settingsWindow() -> NSRect? {
        let owners = Set(NSRunningApplication.runningApplications(withBundleIdentifier: settingsBundleID)
            .map(\.processIdentifier))
        guard !owners.isEmpty, let main = NSScreen.screens.first else { return nil }
        let window = ListedWindow.all().first {
            $0.onScreen && $0.layer == 0 && owners.contains($0.pid) && $0.bounds.width > 200 && $0.bounds.height > 200
        }
        return window.map { cocoa($0.bounds, mainHeight: main.frame.height) }
    }

    @MainActor private static func screen(of window: NSRect) -> NSScreen? {
        let middle = NSPoint(x: window.midX, y: window.midY)
        return NSScreen.screens.first { NSMouseInRect(middle, $0.frame, false) } ?? NSScreen.main
    }
}

/// What the floating window shows: which list, and a row for each app to drag.
struct GrantView: View {
    let pane: Grant.Pane
    let apps: [Grant.Candidate]
    let done: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(alignment: .firstTextBaseline) {
                Text(L("拖进「\(pane.title)」的列表", "Drag into the \(pane.title) list"))
                    .font(.system(size: 13, weight: .semibold)).foregroundStyle(Theme.text)
                Spacer(minLength: 8)
                Button(L("完成", "Done"), action: done).buttonStyle(.quiet).frame(height: 16)
            }
            ForEach(apps) { app in
                HStack(spacing: 10) {
                    Image(nsImage: NSWorkspace.shared.icon(forFile: app.path))
                        .resizable().frame(width: Grant.iconSide, height: Grant.iconSide)
                    VStack(alignment: .leading, spacing: 2) {
                        Text(app.name).font(.system(size: 13, weight: .medium)).foregroundStyle(Theme.text)
                        Text(app.purpose).font(.system(size: 11.5)).foregroundStyle(Theme.muted)
                    }
                    Spacer(minLength: 0)
                }
                .padding(Grant.rowInset)
                .background(Theme.control, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
                // The whole row is the handle; the rest of the window moves the window.
                .overlay(DragHandle(path: app.path))
            }
            Text(L("列表里已经有它却不起作用：先选中点「−」，再拖进去。",
                   "Listed already but without effect: select it, click −, then drag it in."))
                .font(.system(size: 11.5)).foregroundStyle(Theme.muted)
                .fixedSize(horizontal: false, vertical: true)
        }
        .padding(16)
        .frame(width: Grant.width)
        .background(Theme.sheet)
        .fadesBetweenLooks()
    }
}

/// A see-through view over a row that starts a drag of the app the row is for.
struct DragHandle: NSViewRepresentable {
    let path: String

    func makeNSView(context: Context) -> DragSource { DragSource(path: path) }
    func updateNSView(_ view: DragSource, context: Context) { view.path = path }
}

final class DragSource: NSView, NSDraggingSource {
    var path: String
    private var started = false

    init(path: String) {
        self.path = path
        super.init(frame: .zero)
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) { fatalError("not from a nib") }

    /// A drag from here moves the app, not the window.
    override var mouseDownCanMoveWindow: Bool { false }
    /// The window is not the active app's: the first press is already the drag.
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }

    override func mouseDown(with event: NSEvent) { started = false }

    override func mouseDragged(with event: NSEvent) {
        guard !started else { return }
        started = true
        let item = NSDraggingItem(pasteboardWriter: Grant.dragged(path))
        let side = Grant.iconSide
        item.setDraggingFrame(NSRect(x: Grant.rowInset, y: (bounds.height - side) / 2, width: side, height: side),
                              contents: NSWorkspace.shared.icon(forFile: path))
        beginDraggingSession(with: [item], event: event, source: self)
    }

    func draggingSession(_ session: NSDraggingSession,
                         sourceOperationMaskFor context: NSDraggingContext) -> NSDragOperation {
        context == .outsideApplication ? [.copy, .link, .generic] : []
    }
}
