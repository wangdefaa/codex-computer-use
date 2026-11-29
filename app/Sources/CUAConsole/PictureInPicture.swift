import AppKit
import CoreMedia
import ScreenCaptureKit
import SwiftUI

/// Picture in picture: while Computer Use works on a window that is not in front, a
/// small floating window shows that window live.
///
/// It is this app's own, made of three parts that do not know the service exists:
/// the audit log says which app is being worked on (`ActivityTail`), the window
/// server says where that app's window is (`ListedWindow`), and ScreenCaptureKit
/// supplies the picture (`WindowCapture`). Nothing here talks to the service or the
/// engine, and nothing is recorded: frames go from the stream to a layer.
enum PiP {
    static let enabled = "pictureInPicture"
    static let width = "pictureInPictureWidth"
    static let corner = "pictureInPictureCorner"

    /// The service draws its pointer in a window of its own; its app is captured
    /// along with the target's, which is how the pointer gets into the picture.
    static let serviceBundleID = "com.openai.sky.CUAService"

    /// How long the picture stays after the last thing the engine logged.
    static let linger: TimeInterval = 30
    static let previewTime: TimeInterval = 10
    /// How long a stream may send nothing before the picture is given up on (a
    /// window on screen sent its first frame within 0.2 s when measured; a minimised
    /// one never sends any), and how long before it is tried again.
    static let patience: TimeInterval = 1.5
    static let retry: TimeInterval = 10
    static let tick: TimeInterval = 0.3

    static let barHeight: CGFloat = 30
    static let defaultWidth: CGFloat = 380
    static let minWidth: CGFloat = 240
    static let maxWidth: CGFloat = 960
    static let margin: CGFloat = 20

    /// The panel for a picture `width` wide of a window shaped `aspect`.
    static func panelSize(width: CGFloat, aspect: CGFloat) -> NSSize {
        let width = min(max(width, minWidth), maxWidth).rounded()
        return NSSize(width: width, height: (width / max(aspect, 0.2)).rounded() + barHeight)
    }

    /// `frame` moved, not resized, to lie inside `area` (as far as it fits).
    static func fitted(_ frame: NSRect, into area: NSRect) -> NSRect {
        var fitted = frame
        fitted.origin.x = max(area.minX, min(frame.minX, area.maxX - frame.width))
        fitted.origin.y = max(area.minY, min(frame.minY, area.maxY - frame.height))
        return fitted
    }

    static func openSystemSettings() {
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture") {
            NSWorkspace.shared.open(url)
        }
    }

    /// Bring an app to the front: the instance that owns `pid` when there is one,
    /// else the first running under the bundle id. Through Launch Services, because
    /// `NSRunningApplication.activate()` is refused (returns false, nothing moves) when
    /// the asking app has a Dock icon and is not the active one: this app with its
    /// window open and the panel clicked. Measured on macOS 27.2.
    @MainActor static func bringForward(_ app: String, pid: pid_t?) {
        let running = pid.flatMap { NSRunningApplication(processIdentifier: $0) }
            ?? NSRunningApplication.runningApplications(withBundleIdentifier: app).first
        guard let running else { return }
        guard let url = running.bundleURL else {
            running.activate()
            return
        }
        let target = running.processIdentifier
        let configuration = NSWorkspace.OpenConfiguration()
        configuration.activates = true
        NSWorkspace.shared.openApplication(at: url, configuration: configuration) { _, error in
            guard error != nil else { return }
            DispatchQueue.main.async { NSRunningApplication(processIdentifier: target)?.activate() }
        }
    }
}

// MARK: what the engine is working on

/// A line of the engine's log that says an app is being worked on.
struct Activity: Equatable {
    let app: String
    /// The tool that just finished; empty for the check that precedes every call.
    let tool: String

    /// `app_authorised` is written before each call to the service and `action` after
    /// each action; both name the app. No other record is about a window.
    init?(line: String) {
        guard let record = try? JSONSerialization.jsonObject(with: Data(line.utf8)) as? [String: Any],
              let event = record["event"] as? String, event == "app_authorised" || event == "action",
              let app = record["app"] as? String, !app.isEmpty else { return nil }
        self.app = app
        tool = record["tool"] as? String ?? ""
    }
}

/// Reads what is appended to the audit log from the moment it is made; what the log
/// held before that is history, not something happening now. Read only.
final class ActivityTail {
    private let path: String
    private var file: UInt64
    private var offset: UInt64
    private var partial = Data()

    init(path: String) {
        self.path = path
        (file, offset) = Self.look(path)
    }

    private static func look(_ path: String) -> (UInt64, UInt64) {
        let attributes = try? FileManager.default.attributesOfItem(atPath: path)
        return ((attributes?[.systemFileNumber] as? NSNumber)?.uint64Value ?? 0,
                (attributes?[.size] as? NSNumber)?.uint64Value ?? 0)
    }

    /// What was logged since the last call, oldest first.
    func poll() -> [Activity] {
        let (now, size) = Self.look(path)
        // Rolled over to `.1`, or made since: everything under this name is new.
        if now != file || size < offset {
            file = now
            offset = 0
            partial.removeAll()
        }
        guard size > offset, let handle = FileHandle(forReadingAtPath: path) else { return [] }
        defer { try? handle.close() }
        try? handle.seek(toOffset: offset)
        let read = (try? handle.readToEnd()) ?? Data()
        offset += UInt64(read.count)
        partial.append(read)
        var found: [Activity] = []
        // A line still being written waits for its end.
        while let end = partial.firstIndex(of: 0x0A) {
            let line = String(decoding: partial[partial.startIndex..<end], as: UTF8.self)
            partial.removeSubrange(partial.startIndex...end)
            if let activity = Activity(line: line) { found.append(activity) }
        }
        return found
    }
}

// MARK: where its window is

/// A window as the window server lists it. Owner, layer and bounds are given to
/// any process; nothing here needs a permission.
struct ListedWindow: Equatable {
    let id: CGWindowID
    let pid: pid_t
    let layer: Int
    /// In the display space: points, origin at the main display's top left.
    let bounds: CGRect
    let onScreen: Bool

    var area: CGFloat { bounds.width * bounds.height }

    /// Those on screen front to back, then the rest (other Spaces, minimised).
    static func all() -> [ListedWindow] {
        func read(_ options: CGWindowListOption, onScreen: Bool) -> [ListedWindow] {
            let listed = CGWindowListCopyWindowInfo(options, kCGNullWindowID) as? [[String: Any]] ?? []
            return listed.compactMap { entry in
                guard let id = entry[kCGWindowNumber as String] as? Int,
                      let pid = entry[kCGWindowOwnerPID as String] as? Int,
                      (entry[kCGWindowAlpha as String] as? Double ?? 1) > 0,
                      let box = entry[kCGWindowBounds as String] as? NSDictionary,
                      let bounds = CGRect(dictionaryRepresentation: box as CFDictionary) else { return nil }
                return ListedWindow(id: CGWindowID(id), pid: pid_t(pid),
                                    layer: entry[kCGWindowLayer as String] as? Int ?? 0,
                                    bounds: bounds, onScreen: onScreen)
            }
        }
        let front = read([.optionOnScreenOnly, .excludeDesktopElements], onScreen: true)
        let seen = Set(front.map(\.id))
        return front + read([.optionAll, .excludeDesktopElements], onScreen: false).filter { !seen.contains($0.id) }
    }

    /// The window a person would say the app is showing: its frontmost ordinary one.
    /// A sheet or dialog sits wholly inside the window it belongs to, and then that
    /// window is the answer, so the picture does not shrink to the dialog. Wholly:
    /// a second document opened over the first is offset from it and sticks out,
    /// and must stay the answer itself (measured: nine tenths inside, and taken for
    /// a dialog while the bar was four fifths). With nothing on screen (another
    /// Space, minimised), the largest.
    static func target(in windows: [ListedWindow], of pids: Set<pid_t>) -> ListedWindow? {
        let ordinary = windows.filter {
            pids.contains($0.pid) && $0.layer == 0 && $0.bounds.width >= 200 && $0.bounds.height >= 120
        }
        let shown = ordinary.filter(\.onScreen)
        guard var chosen = shown.first else { return ordinary.max { $0.area < $1.area } }
        for behind in shown.dropFirst()
        where behind.area > chosen.area * 1.5 && behind.bounds.intersection(chosen.bounds).area >= chosen.area * 0.98 {
            chosen = behind
        }
        return chosen
    }
}

private extension CGRect {
    var area: CGFloat { isNull ? 0 : width * height }
}

// MARK: the picture

/// What the stream is asked for, in terms that can be compared: when none of it has
/// changed, the stream is left alone.
struct CapturePlan: Equatable {
    let window: CGWindowID
    let onScreen: Bool
    let bounds: CGRect
    /// How wide the picture is drawn, in pixels; nothing finer is captured.
    let pixels: Int
    /// Whether the service has a window to capture along with the target's.
    let pointer: Bool
    /// The processes that have a window, on screen or not. One more of them is one
    /// more to leave out of the picture, so the stream is told (see `stream`).
    var crowd: Set<pid_t> = []

    var aspect: CGFloat { bounds.height > 0 ? bounds.width / bounds.height : 1.6 }

    /// Two ways to ask for the same picture of a window on screen.
    ///
    /// `apps` names the target's app and the service as what to capture. The system
    /// then counts the app as being shared: each of its windows gets a sharing pill
    /// over its close, minimise and zoom buttons, and those three leave the
    /// accessibility tree, which is what the agent reads (measured on macOS 27.2).
    /// `display` asks for the display with every other app left out. It is the one
    /// used; `apps` stays for `--pip-probe … --style=apps` to show the difference.
    enum Style: String {
        case display, apps
    }

    static let style = Style.display

    /// The filter and the configuration for this plan, from what can be shared now.
    ///
    /// A window on screen is captured from its display: every window its app has
    /// there (menus, sheets) and the service's pointer, in their own order, without
    /// whatever other apps have in front, cropped to the window. A window that is
    /// not on screen has no place on a display, so it is captured alone, and the
    /// pointer is not in the picture.
    func stream(from content: SCShareableContent,
                style: Style = CapturePlan.style) -> (SCContentFilter, SCStreamConfiguration)? {
        guard let target = content.windows.first(where: { $0.windowID == window }) else { return nil }
        let configuration = SCStreamConfiguration()
        configuration.minimumFrameInterval = CMTime(value: 1, timescale: 30)
        configuration.queueDepth = 4
        configuration.pixelFormat = kCVPixelFormatType_32BGRA
        configuration.showsCursor = false
        configuration.scalesToFit = true
        configuration.ignoreShadowsSingleWindow = true
        let filter: SCContentFilter
        var size = bounds.size
        let display = content.displays.max {
            $0.frame.intersection(bounds).area < $1.frame.intersection(bounds).area
        }
        if onScreen, let app = target.owningApplication, let display,
           display.frame.intersection(bounds).area > 0 {
            let wanted = content.applications.filter {
                $0.processID == app.processID || $0.bundleIdentifier == PiP.serviceBundleID
            }
            switch style {
            case .display:
                // An app that starts later is not on this list: `crowd` changes with
                // it, and the stream is given a new list.
                let others = content.applications.filter { other in
                    !wanted.contains { $0.processID == other.processID }
                }
                filter = SCContentFilter(display: display, excludingApplications: others, exceptingWindows: [])
            case .apps:
                filter = SCContentFilter(display: display, including: wanted, exceptingWindows: [])
            }
            let visible = bounds.intersection(display.frame)
            configuration.sourceRect = visible.offsetBy(dx: -display.frame.minX, dy: -display.frame.minY)
            size = visible.size
        } else {
            filter = SCContentFilter(desktopIndependentWindow: target)
        }
        let scale = min(CGFloat(filter.pointPixelScale), CGFloat(pixels) / max(size.width, 1))
        configuration.width = max(2, Int(size.width * scale) & ~1)
        configuration.height = max(2, Int(size.height * scale) & ~1)
        return (filter, configuration)
    }
}

/// A running stream, handing each finished frame over on the main queue.
final class WindowCapture: NSObject, SCStreamOutput, SCStreamDelegate, @unchecked Sendable {
    private let frames = DispatchQueue(label: "com.codex-computer-use.console.pip")
    private var stream: SCStream?
    private let onFrame: @MainActor (IOSurface) -> Void
    private let onStop: @MainActor (String) -> Void

    init(onFrame: @escaping @MainActor (IOSurface) -> Void, onStop: @escaping @MainActor (String) -> Void) {
        self.onFrame = onFrame
        self.onStop = onStop
    }

    @MainActor func start(_ filter: SCContentFilter, _ configuration: SCStreamConfiguration) async throws {
        let stream = SCStream(filter: filter, configuration: configuration, delegate: self)
        try stream.addStreamOutput(self, type: .screen, sampleHandlerQueue: frames)
        try await stream.startCapture()
        self.stream = stream
    }

    @MainActor func update(_ filter: SCContentFilter, _ configuration: SCStreamConfiguration) async throws {
        guard let stream else { return }
        try await stream.updateContentFilter(filter)
        try await stream.updateConfiguration(configuration)
    }

    @MainActor func stop() async {
        guard let stream else { return }
        self.stream = nil
        try? await stream.stopCapture()
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sampleBuffer: CMSampleBuffer,
                of type: SCStreamOutputType) {
        // Only frames with a picture in them: an idle or blank one carries none.
        guard type == .screen, sampleBuffer.isValid,
              let attachments = (CMSampleBufferGetSampleAttachmentsArray(
                  sampleBuffer, createIfNecessary: false) as? [[SCStreamFrameInfo: Any]])?.first,
              let status = attachments[.status] as? Int, SCFrameStatus(rawValue: status) == .complete,
              let buffer = sampleBuffer.imageBuffer,
              let surface = CVPixelBufferGetIOSurface(buffer)?.takeUnretainedValue() else { return }
        let frame = unsafeBitCast(surface, to: IOSurface.self)
        DispatchQueue.main.async { MainActor.assumeIsolated { self.onFrame(frame) } }
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        let reason = error.localizedDescription
        DispatchQueue.main.async { MainActor.assumeIsolated { self.onStop(reason) } }
    }
}

// MARK: the floating window

/// What the floating window shows besides the picture.
@MainActor
@Observable
final class PiPModel {
    var name = ""
    var icon: NSImage?
    var tool = ""
    var aspect: CGFloat = 1.6
    /// The frames are put straight into this layer.
    @ObservationIgnored let video: CALayer = {
        let layer = CALayer()
        layer.backgroundColor = NSColor.black.cgColor
        layer.contentsGravity = .resizeAspect
        layer.autoresizingMask = [.layerWidthSizable, .layerHeightSizable]
        return layer
    }()
    @ObservationIgnored var close: () -> Void = {}
    @ObservationIgnored var reveal: () -> Void = {}
}

/// The layer the frames land in. The window is dragged by it.
struct VideoSurface: NSViewRepresentable {
    let video: CALayer

    final class Host: NSView {
        private let video: CALayer

        init(video: CALayer) {
            self.video = video
            super.init(frame: .zero)
            wantsLayer = true
        }

        @available(*, unavailable)
        required init?(coder: NSCoder) { fatalError("not from a nib") }

        override func makeBackingLayer() -> CALayer {
            let root = CALayer()
            root.backgroundColor = NSColor.black.cgColor
            root.addSublayer(video)
            return root
        }

        override func layout() {
            super.layout()
            CATransaction.begin()
            CATransaction.setDisableActions(true)
            video.frame = bounds
            CATransaction.commit()
        }

        // The panel never becomes the key window, so every click on it is a first one.
        override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
        override var mouseDownCanMoveWindow: Bool { true }
        override func mouseDown(with event: NSEvent) { window?.performDrag(with: event) }
    }

    func makeNSView(context: Context) -> Host { Host(video: video) }
    func updateNSView(_ view: Host, context: Context) {}
}

/// The picture over a strip that names the app and the tool. Dark in both
/// appearances, like any player.
struct PiPView: View {
    let model: PiPModel

    var body: some View {
        let shape = RoundedRectangle(cornerRadius: 11, style: .continuous)
        VStack(spacing: 0) {
            VideoSurface(video: model.video)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            HStack(spacing: 7) {
                if let icon = model.icon {
                    Image(nsImage: icon).resizable().frame(width: 16, height: 16)
                }
                Text(model.name).font(.system(size: 12, weight: .medium))
                    .foregroundStyle(Color.white.opacity(0.92)).lineLimit(1)
                Text(model.tool).font(.system(size: 11, design: .monospaced))
                    .foregroundStyle(Color.white.opacity(0.5)).lineLimit(1)
                Spacer(minLength: 4)
                PiPButton(symbol: "macwindow", help: L("切到这个窗口", "Go to the window"), action: model.reveal)
                PiPButton(symbol: "xmark", help: L("收起", "Close"), action: model.close)
            }
            .padding(.leading, 10)
            .padding(.trailing, 5)
            .frame(height: PiP.barHeight)
        }
        .background(Color(white: 0.11))
        .clipShape(shape)
        .overlay(shape.strokeBorder(Color.white.opacity(0.14), lineWidth: 0.5))
    }
}

private struct PiPButton: View {
    let symbol: String
    let help: String
    let action: () -> Void
    @State private var hovering = false

    var body: some View {
        Button(action: action) {
            Image(systemName: symbol)
                .font(.system(size: 10.5, weight: .semibold))
                .foregroundStyle(Color.white.opacity(hovering ? 0.95 : 0.6))
                .frame(width: 24, height: 22)
                .background(Color.white.opacity(hovering ? 0.12 : 0),
                            in: RoundedRectangle(cornerRadius: 6, style: .continuous))
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { hovering = $0 }
        .help(help)
    }
}

/// The panel never becomes the key window, so every click on its buttons is a first one.
private final class FirstClickHost<Content: View>: NSHostingView<Content> {
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
}

/// Floats over every Space and never takes the keyboard or the front from whatever
/// the person is working in.
final class PiPPanel: NSPanel, NSWindowDelegate {
    private let model: PiPModel
    private var leaving = false

    init(model: PiPModel) {
        self.model = model
        super.init(contentRect: NSRect(origin: .zero, size: PiP.panelSize(width: PiP.defaultWidth, aspect: 1.6)),
                   styleMask: [.borderless, .nonactivatingPanel, .resizable], backing: .buffered, defer: true)
        isFloatingPanel = true
        level = .floating
        hidesOnDeactivate = false
        collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .ignoresCycle]
        isOpaque = false
        backgroundColor = .clear
        hasShadow = true
        isReleasedWhenClosed = false
        isExcludedFromWindowsMenu = true
        let hosting = FirstClickHost(rootView: PiPView(model: model))
        // The panel sets its own size; the view inside follows it.
        hosting.sizingOptions = []
        contentView = hosting
        delegate = self
    }

    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }

    /// Size the panel for `aspect` at the width it was last given, with the corner
    /// it was last left at (bottom right of the main screen to begin with) kept.
    func fit(aspect: CGFloat) {
        let store = Preferences.store
        let kept = isVisible ? frame.width : CGFloat(store.double(forKey: PiP.width))
        let size = PiP.panelSize(width: kept > 0 ? kept : PiP.defaultWidth, aspect: aspect)
        let screen = (isVisible ? self.screen : nil) ?? NSScreen.main ?? NSScreen.screens.first
        let area = screen?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
        var corner = NSPoint(x: area.maxX - PiP.margin, y: area.minY + PiP.margin)
        if isVisible {
            corner = NSPoint(x: frame.maxX, y: frame.minY)
        } else if let saved = store.string(forKey: PiP.corner) {
            let point = NSPointFromString(saved)
            if NSScreen.screens.contains(where: { $0.frame.insetBy(dx: -1, dy: -1).contains(point) }) { corner = point }
        }
        let wanted = NSRect(x: corner.x - size.width, y: corner.y, width: size.width, height: size.height)
        let home = NSScreen.screens.first { $0.frame.intersects(wanted) }?.visibleFrame ?? area
        setFrame(PiP.fitted(wanted, into: home), display: true)
        invalidateShadow()
    }

    func present() {
        leaving = false
        if !isVisible {
            alphaValue = 0
            orderFrontRegardless()
        }
        NSAnimationContext.runAnimationGroup { context in
            context.duration = 0.18
            animator().alphaValue = 1
        }
    }

    func dismiss() {
        guard isVisible, !leaving else { return }
        leaving = true
        NSAnimationContext.runAnimationGroup({ context in
            context.duration = 0.18
            animator().alphaValue = 0
        }, completionHandler: {
            MainActor.assumeIsolated {
                guard self.leaving else { return }
                self.leaving = false
                self.orderOut(nil)
            }
        })
    }

    func windowWillResize(_ sender: NSWindow, to frameSize: NSSize) -> NSSize {
        PiP.panelSize(width: frameSize.width, aspect: model.aspect)
    }

    func windowDidEndLiveResize(_ notification: Notification) { remember() }
    func windowDidMove(_ notification: Notification) { remember() }

    private func remember() {
        guard isVisible, !leaving else { return }
        Preferences.store.set(Double(frame.width), forKey: PiP.width)
        Preferences.store.set(NSStringFromPoint(NSPoint(x: frame.maxX, y: frame.minY)), forKey: PiP.corner)
    }
}

// MARK: putting them together

@MainActor
@Observable
final class PictureInPicture {
    /// Whether this app may capture the screen, as of the last look. A grant made
    /// while the app runs counts from its next launch.
    private(set) var access = CGPreflightScreenCaptureAccess()
    /// Why the last attempt showed nothing, for the settings page.
    private(set) var trouble = ""

    @ObservationIgnored let model = PiPModel()
    @ObservationIgnored private var panel: PiPPanel?
    @ObservationIgnored private var tail: ActivityTail?
    @ObservationIgnored private var auditPath = ""
    @ObservationIgnored private var timer: Timer?

    private struct Showing {
        let app: String
        let preview: Bool
        var plan: CapturePlan
        let capture: WindowCapture
        /// Whether any frame has come, and how many since the stream last changed.
        var framed = false
        var frames = 0
        var since = Date()
    }

    @ObservationIgnored private var showing: Showing?
    /// Counts every start and stop, so an answer that arrives late is dropped.
    @ObservationIgnored private var turn = 0
    @ObservationIgnored private var busy = false
    @ObservationIgnored private var until = Date.distantPast
    @ObservationIgnored private var lastActivity = Date.distantPast
    /// Closed by hand: stays away until the engine has been quiet for a while.
    @ObservationIgnored private var dismissed = false
    /// A window that is not on screen sent nothing: not tried again before this.
    @ObservationIgnored private var retryAfter = Date.distantPast

    var enabled: Bool { Preferences.store.bool(forKey: PiP.enabled) }

    init() {
        model.close = { [weak self] in
            self?.dismissed = true
            self?.hide()
        }
        model.reveal = { [weak self] in
            guard let showing = self?.showing else { return }
            let owner = ListedWindow.all().first { $0.id == showing.plan.window }?.pid
            PiP.bringForward(showing.app, pid: owner)
        }
    }

    /// Where the engine's log is. Called once the engine has said.
    func follow(audit path: String) {
        auditPath = path
        refresh()
    }

    /// Take the setting as it stands: follow the log while it is on, stop when off.
    /// Turning it on is also when the system is asked for the permission.
    func refresh(asking: Bool = false) {
        access = CGPreflightScreenCaptureAccess()
        guard enabled, !auditPath.isEmpty else {
            timer?.invalidate()
            timer = nil
            tail = nil
            hide()
            return
        }
        if asking && !access { access = CGRequestScreenCaptureAccess() }
        guard timer == nil else { return }
        tail = ActivityTail(path: auditPath)
        let timer = Timer(timeInterval: PiP.tick, repeats: true) { [weak self] _ in
            MainActor.assumeIsolated { self?.tick() }
        }
        timer.tolerance = 0.1
        RunLoop.main.add(timer, forMode: .common)
        self.timer = timer
    }

    private func tick() {
        for activity in tail?.poll() ?? [] { note(activity) }
        guard showing != nil else { return }
        if Date() > until { hide() } else { keepUp() }
    }

    /// The engine logged something about an app.
    func note(_ activity: Activity) {
        let now = Date()
        if now.timeIntervalSince(lastActivity) > PiP.linger { dismissed = false }
        lastActivity = now
        if !activity.tool.isEmpty { model.tool = activity.tool }
        guard !dismissed else { return }
        if let showing, showing.app == activity.app, !showing.preview {
            until = now.addingTimeInterval(PiP.linger)
        } else if !busy {
            show(activity.app, for: PiP.linger)
        }
    }

    /// Show the window behind this app's for a few seconds: a way to see that the
    /// permission is in place without setting an agent to work.
    func preview() {
        let own = ProcessInfo.processInfo.processIdentifier
        let behind = ListedWindow.all().first {
            $0.onScreen && $0.layer == 0 && $0.pid != own && $0.bounds.width >= 200 && $0.bounds.height >= 120
        }
        guard let behind, let app = NSRunningApplication(processIdentifier: behind.pid)?.bundleIdentifier else {
            trouble = L("没有别的窗口可以显示。", "There is no other window to show.")
            return
        }
        dismissed = false
        model.tool = L("预览", "preview")
        show(app, for: PiP.previewTime, preview: true)
    }

    private func pids(of app: String) -> Set<pid_t> {
        Set(NSRunningApplication.runningApplications(withBundleIdentifier: app).map(\.processIdentifier))
    }

    private func isFront(_ app: String) -> Bool {
        NSWorkspace.shared.frontmostApplication?.bundleIdentifier == app
    }

    private func plan(for app: String, in windows: [ListedWindow]) -> CapturePlan? {
        guard let window = ListedWindow.target(in: windows, of: pids(of: app)) else { return nil }
        let service = pids(of: PiP.serviceBundleID)
        let scale = panel?.backingScaleFactor ?? NSScreen.main?.backingScaleFactor ?? 2
        let width = panel.map { $0.isVisible ? $0.frame.width : 0 } ?? 0
        let stored = CGFloat(Preferences.store.double(forKey: PiP.width))
        let points = width > 0 ? width : stored > 0 ? stored : PiP.defaultWidth
        return CapturePlan(window: window.id, onScreen: window.onScreen, bounds: window.bounds,
                           pixels: Int(points * scale),
                           pointer: windows.contains { service.contains($0.pid) },
                           crowd: Set(windows.map(\.pid)))
    }

    private func show(_ app: String, for time: TimeInterval, preview: Bool = false) {
        access = CGPreflightScreenCaptureAccess()
        guard access else {
            trouble = L("没有屏幕录制权限。", "Screen Recording is not allowed.")
            return
        }
        // In front, the window itself is what the person is looking at.
        if !preview && isFront(app) { return hide() }
        guard let plan = plan(for: app, in: ListedWindow.all()) else {
            trouble = L("没有找到 \(app) 的窗口。", "No window of \(app) was found.")
            return hide()
        }
        if !plan.onScreen && Date() < retryAfter { return }
        turn += 1
        let mine = turn
        busy = true
        let old = showing?.capture
        showing = nil
        let capture = WindowCapture(
            onFrame: { [weak self] frame in self?.take(frame, turn: mine) },
            onStop: { [weak self] reason in self?.stopped(reason, turn: mine) })
        Task {
            defer { busy = false }
            await old?.stop()
            do {
                let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false)
                guard let (filter, configuration) = plan.stream(from: content) else {
                    throw CocoaError(.fileNoSuchFile)
                }
                try await capture.start(filter, configuration)
            } catch {
                if mine == turn {
                    trouble = error.localizedDescription
                    panel?.dismiss()
                }
                return
            }
            guard mine == turn else { return await capture.stop() }
            trouble = ""
            let running = NSRunningApplication.runningApplications(withBundleIdentifier: app).first
            model.name = running?.localizedName ?? app
            model.icon = running?.icon
            model.aspect = plan.aspect
            model.video.contents = nil
            showing = Showing(app: app, preview: preview, plan: plan, capture: capture)
            until = Date().addingTimeInterval(time)
            let panel = self.panel ?? PiPPanel(model: model)
            self.panel = panel
            // Sized now, shown with its first frame (`take`), so it never opens black.
            panel.fit(aspect: plan.aspect)
        }
    }

    private func take(_ frame: IOSurface, turn mine: Int) {
        guard mine == turn, showing != nil else { return }
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        model.video.contents = frame
        CATransaction.commit()
        showing?.frames += 1
        if showing?.framed == false {
            showing?.framed = true
            panel?.present()
        }
    }

    private func stopped(_ reason: String, turn mine: Int) {
        guard mine == turn else { return }
        trouble = reason
        hide()
    }

    /// Follow the window: where it is, how big, whether it is still the one, and
    /// whether the app has come to the front.
    private func keepUp() {
        guard let showing, !busy else { return }
        if !showing.preview && isFront(showing.app) { return hide() }
        // Nothing is coming: the stream never started sending, or the window left the
        // screen and what is left of it draws nothing (minimised). A still picture
        // would pass for a live one, so there is none.
        if (!showing.framed || (!showing.plan.onScreen && showing.frames == 0)),
           Date().timeIntervalSince(showing.since) > PiP.patience {
            trouble = L("这个窗口现在没有画面（比如最小化了）。", "This window has no picture now (minimised, perhaps).")
            retryAfter = Date().addingTimeInterval(PiP.retry)
            return hide()
        }
        guard let plan = plan(for: showing.app, in: ListedWindow.all()) else { return hide() }
        guard plan != showing.plan else { return }
        let mine = turn
        busy = true
        Task {
            defer { busy = false }
            guard let content = try? await SCShareableContent.excludingDesktopWindows(
                      false, onScreenWindowsOnly: false),
                  let (filter, configuration) = plan.stream(from: content), mine == turn else { return }
            do {
                try await showing.capture.update(filter, configuration)
            } catch {
                if mine == turn { stopped(error.localizedDescription, turn: mine) }
                return
            }
            guard mine == turn else { return }
            self.showing?.plan = plan
            self.showing?.frames = 0
            self.showing?.since = Date()
            if abs(plan.aspect - model.aspect) > 0.005 {
                model.aspect = plan.aspect
                panel?.fit(aspect: plan.aspect)
            }
        }
    }

    private func hide() {
        turn += 1
        panel?.dismiss()
        guard let capture = showing?.capture else { return }
        showing = nil
        Task { await capture.stop() }
    }
}

// MARK: a check without a person

extension PictureInPicture {
    /// `--pip-probe DIR [BUNDLE-ID] [--frame] [--style=display|apps]`: say in
    /// `DIR/probe.json` whether this app may capture, and, when it may, capture the
    /// named app's window for two seconds and count what arrives, and how many
    /// sharing pills the system put on that app's windows meanwhile. `--frame` also
    /// keeps the last frame as a PNG, so name an app whose window you do not mind
    /// being written to a file.
    ///
    /// Start it through `open -n -W -a "CUA Console.app" --args --pip-probe …`: run
    /// from a shell, the permission asked about is the shell's, not this app's.
    nonisolated static func probe(into folder: String, app: String?, keepFrame: Bool,
                                  style: CapturePlan.Style = CapturePlan.style) -> Never {
        Task { @MainActor in
            let report = await runProbe(into: folder, app: app, keepFrame: keepFrame, style: style)
            try? FileManager.default.createDirectory(atPath: folder, withIntermediateDirectories: true)
            let data = try? JSONSerialization.data(withJSONObject: report, options: [.prettyPrinted, .sortedKeys])
            try? data?.write(to: URL(fileURLWithPath: folder + "/probe.json"))
            exit(0)
        }
        MainActor.assumeIsolated {
            let application = NSApplication.shared
            application.setActivationPolicy(.accessory)
            application.run()
        }
        exit(1)
    }

    private static func runProbe(into folder: String, app: String?, keepFrame: Bool,
                                 style: CapturePlan.Style) async -> [String: Any] {
        try? FileManager.default.createDirectory(atPath: folder, withIntermediateDirectories: true)
        var report: [String: Any] = ["access": CGPreflightScreenCaptureAccess()]
        guard report["access"] as? Bool == true else { return report }
        do {
            let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false)
            report["displays"] = content.displays.count
            report["windows"] = content.windows.count
            report["applications"] = content.applications.count
            guard let app else { return report }
            let windows = ListedWindow.all()
            let pids = Set(NSRunningApplication.runningApplications(withBundleIdentifier: app)
                .map(\.processIdentifier))
            let service = Set(NSRunningApplication.runningApplications(withBundleIdentifier: PiP.serviceBundleID)
                .map(\.processIdentifier))
            guard let window = ListedWindow.target(in: windows, of: pids) else {
                report["error"] = "no window of \(app)"
                return report
            }
            let plan = CapturePlan(window: window.id, onScreen: window.onScreen, bounds: window.bounds,
                                   pixels: 760, pointer: windows.contains { service.contains($0.pid) })
            guard let (filter, configuration) = plan.stream(from: content, style: style) else {
                report["error"] = "the window is not shareable"
                return report
            }
            report["style"] = style.rawValue
            report["target"] = ["onScreen": plan.onScreen, "pointer": plan.pointer,
                                "width": configuration.width, "height": configuration.height]
            // The sharing pill is a small window of the captured app's, on screen only meanwhile.
            func pills() -> Int {
                ListedWindow.all().filter {
                    pids.contains($0.pid) && $0.onScreen && $0.layer == 0
                        && $0.bounds.width < 200 && $0.bounds.height < 60
                }.count
            }
            report["pillsBefore"] = pills()
            var frames = 0
            var first: Double?
            var last: IOSurface?
            let began = Date()
            let capture = WindowCapture(onFrame: { frame in
                frames += 1
                first = first ?? Date().timeIntervalSince(began) * 1000
                last = frame
            }, onStop: { reason in report["stopped"] = reason })
            try await capture.start(filter, configuration)
            try? await Task.sleep(for: .seconds(1.5))
            report["pillsMeanwhile"] = pills()
            try? await Task.sleep(for: .seconds(0.5))
            await capture.stop()
            report["frames"] = frames
            report["firstFrameMs"] = first.map { Int($0) } ?? -1
            if keepFrame, let last {
                let image = CIImage(ioSurface: unsafeBitCast(last, to: IOSurfaceRef.self))
                let bitmap = NSBitmapImageRep(ciImage: image)
                try? bitmap.representation(using: .png, properties: [:])?
                    .write(to: URL(fileURLWithPath: folder + "/frame.png"))
            }
        } catch {
            report["error"] = error.localizedDescription
        }
        return report
    }
}
