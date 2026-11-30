import AppKit
import Observation
import SwiftUI

/// `CUAConsole --approve`: the engine's "may Computer Use …?" asked in a window.
///
/// The engine starts this as a child, writes the question on stdin and reads one
/// line of JSON from stdout: `{"answer": "deny" | "temporary" | "always" | "timeout"}`.
/// This process decides nothing and writes no file. The engine holds the approval
/// lock while it waits, records the answer and applies it, and it refuses to drive
/// this app whatever the policy says, so the buttons here cannot be clicked by the
/// agent that is being asked about. Anything but a clean answer (a crash, a missing
/// request) makes the engine ask through its system dialog instead.
@MainActor
enum ApprovalPrompt {
    static let answers = ["deny", "temporary", "always", "timeout"]
    private static var window: NSPanel?
    private static var model: PromptModel?

    nonisolated static func run() -> Never {
        let input = FileHandle.standardInput.readDataToEndOfFile()
        guard let request = PromptRequest(json: input) else {
            FileHandle.standardError.write(Data("CUAConsole --approve: no usable request on stdin\n".utf8))
            exit(2)
        }
        // This is the main thread: the process has done nothing but read stdin.
        MainActor.assumeIsolated {
            present(request)
            NSApplication.shared.run()
        }
        exit(2)
    }

    private static func present(_ request: PromptRequest) {
        let application = NSApplication.shared
        application.setActivationPolicy(.accessory)
        Preferences.applyAppearance(to: application)
        let model = PromptModel(request: request) { answer in finish(answer) }
        let hosting = NSHostingView(rootView: PromptView(model: model))
        let panel = NSPanel(contentRect: NSRect(x: 0, y: 0, width: 440, height: 380),
                            styleMask: [.titled, .fullSizeContentView], backing: .buffered, defer: false)
        panel.title = L("Codex Computer Use 授权", "Codex Computer Use approval")
        panel.titleVisibility = .hidden
        panel.titlebarAppearsTransparent = true
        panel.isMovableByWindowBackground = true
        panel.isReleasedWhenClosed = false
        panel.hidesOnDeactivate = false
        // Above ordinary windows and on whichever space is showing: it must be seen.
        panel.level = .modalPanel
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        panel.contentView = hosting
        panel.setContentSize(hosting.fittingSize)
        let mouse = NSEvent.mouseLocation
        let screen = NSScreen.screens.first { NSMouseInRect(mouse, $0.frame, false) } ?? NSScreen.main
        if let visible = screen?.visibleFrame {
            let size = panel.frame.size
            panel.setFrameOrigin(NSPoint(x: visible.midX - size.width / 2,
                                         y: visible.midY - size.height / 2 + visible.height * 0.08))
        }
        window = panel
        self.model = model
        application.activate(ignoringOtherApps: true)
        panel.makeKeyAndOrderFront(nil)
        panel.orderFrontRegardless()
        model.start()
    }

    private static func finish(_ answer: String) -> Never {
        let reply = answers.contains(answer) ? answer : "deny"
        FileHandle.standardOutput.write(Data("{\"answer\": \"\(reply)\"}\n".utf8))
        exit(0)
    }
}

@MainActor
@Observable
final class PromptModel {
    let request: PromptRequest
    private(set) var remaining: Double
    /// The two buttons that allow stay off for a moment after the window appears,
    /// so a click that was on its way to something else does not land on them.
    private(set) var armed = false
    private let shown = Date()
    private let done: (String) -> Void
    private var timer: Timer?

    init(request: PromptRequest, done: @escaping (String) -> Void) {
        self.request = request
        self.done = done
        remaining = Double(request.timeout)
    }

    func start() {
        timer = Timer.scheduledTimer(withTimeInterval: 0.1, repeats: true) { [weak self] _ in
            MainActor.assumeIsolated { self?.tick() }
        }
    }

    private func tick() {
        let elapsed = Date().timeIntervalSince(shown)
        if !armed, elapsed > 0.8 { armed = true }
        remaining = max(Double(request.timeout) - elapsed, 0)
        if remaining <= 0 {
            timer?.invalidate()
            done("timeout")
        }
    }

    func answer(_ value: String) {
        guard value == "deny" || armed else { return }
        timer?.invalidate()
        done(value)
    }

    /// For a picture of the window: as it looks once the buttons are live.
    func arm() { armed = true }
}

struct PromptView: View {
    let model: PromptModel

    private var request: PromptRequest { model.request }

    /// What is asked about, named the same way whichever it is: an app's name, a site's host.
    private var title: String {
        switch request.kind {
        case "read": return L("AI 想读取「\(request.host)」", "An AI agent wants to read “\(request.host)”")
        case "write": return L("AI 想操作「\(request.host)」", "An AI agent wants to control “\(request.host)”")
        default:
            let name = request.name.isEmpty ? request.identifier : request.name
            return L("AI 想操作「\(name)」", "An AI agent wants to control “\(name)”")
        }
    }

    /// What kind of thing it is and what it is called exactly, in the fixed-width face.
    private var identity: String {
        request.isSite ? L("网站", "Site") + " · " + request.host : L("应用", "App") + " · " + request.identifier
    }

    /// What saying yes lets the agent do, in a line.
    private var scope: String {
        switch request.kind {
        case "read": return L("列出这个网站的标签页，读取页面文字", "List this site's tabs and read the text of its pages")
        case "write": return L("点击、跳转、占用标签页，也包括读取页面", "Click, navigate and hold tabs, reading included")
        default: return L("读取窗口内容和截图，点击、输入、拖动", "Read its windows and screenshots; click, type and drag")
        }
    }

    private var hints: [String] {
        var lines: [String] = []
        if let warning = request.warning { lines.append(warning) }
        if let risk = request.risk { lines.append(L("风险等级：\(risk)", "Risk level: \(risk)")) }
        if let hint = request.isSite ? RiskHint.site(level: request.kind) : RiskHint.app(request.identifier) {
            lines.append(hint)
        }
        return lines
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(alignment: .top, spacing: 14) {
                icon
                VStack(alignment: .leading, spacing: 4) {
                    Text(title).font(.system(size: 16, weight: .semibold)).foregroundStyle(Theme.text)
                        .fixedSize(horizontal: false, vertical: true)
                    Text(identity)
                        .font(.system(size: 11.5, design: .monospaced))
                        .foregroundStyle(Theme.muted)
                        .textSelection(.enabled)
                        .fixedSize(horizontal: false, vertical: true)
                    Text(scope)
                        .font(.system(size: 12))
                        .foregroundStyle(Theme.text2)
                        .fixedSize(horizontal: false, vertical: true)
                        .padding(.top, 2)
                }
                Spacer(minLength: 0)
            }
            .padding(.top, 34)
            .padding(.horizontal, 22)

            VStack(alignment: .leading, spacing: 14) {
                if !hints.isEmpty {
                    VStack(alignment: .leading, spacing: 6) {
                        ForEach(hints, id: \.self) { hint in
                            HStack(alignment: .firstTextBaseline, spacing: 8) {
                                Image(systemName: "exclamationmark.triangle")
                                    .font(.system(size: 11, weight: .semibold)).foregroundStyle(Theme.amber)
                                Text(hint).font(Theme.body).foregroundStyle(Theme.text)
                                    .fixedSize(horizontal: false, vertical: true)
                            }
                        }
                    }
                    .padding(.horizontal, 12)
                    .padding(.vertical, 10)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(Theme.amber.opacity(0.12),
                                in: RoundedRectangle(cornerRadius: 10, style: .continuous))
                }
                VStack(alignment: .leading, spacing: 0) {
                    fact(L("允许 \(request.duration)", "Allow for \(request.duration)"),
                         L("这段时间内不再询问", "Not asked about again for that long"))
                    Rectangle().fill(Theme.line).frame(height: 0.5).padding(.leading, 12)
                    fact(L("始终允许", "Always allow"),
                         L("写进名单，以后不再询问", "Goes on the list; never asked again"))
                }
                .card(radius: 10)
            }
            .padding(.horizontal, 22)
            .padding(.top, 18)

            HStack(spacing: 10) {
                GeometryReader { bar in
                    ZStack(alignment: .leading) {
                        Capsule().fill(Theme.track)
                        Capsule().fill(Theme.muted)
                            .frame(width: bar.size.width * model.remaining / Double(max(request.timeout, 1)))
                    }
                }
                .frame(height: 3)
                Text(L("\(Int(model.remaining.rounded(.up))) 秒后按拒绝处理",
                       "Counts as no in \(Int(model.remaining.rounded(.up))) s"))
                    .font(.system(size: 11)).foregroundStyle(Theme.muted).monospacedDigit()
                    .fixedSize()
            }
            .padding(.horizontal, 22)
            .padding(.top, 16)

            Text(L("这个窗口开着的时候，所有操作都暂停。", "Nothing runs while this window is open."))
                .font(.system(size: 11)).foregroundStyle(Theme.faint)
                .padding(.horizontal, 22)
                .padding(.top, 6)
                .padding(.bottom, 16)

            Rectangle().fill(Theme.line).frame(height: 0.5)
            HStack(spacing: 8) {
                // Return and Esc both mean no: a stray key never approves.
                Button(L("拒绝", "Deny")) { model.answer("deny") }
                    .buttonStyle(PillButtonStyle(prominent: true, large: true))
                    .keyboardShortcut(.defaultAction)
                Button("") { model.answer("deny") }
                    .keyboardShortcut(.cancelAction)
                    .frame(width: 0, height: 0).opacity(0).accessibilityHidden(true)
                Spacer()
                Button(L("允许 \(request.duration)", "Allow for \(request.duration)")) { model.answer("temporary") }
                    .buttonStyle(.pillLarge)
                    .disabled(!model.armed)
                Button(L("始终允许", "Always Allow")) { model.answer("always") }
                    .buttonStyle(.pillLarge)
                    .disabled(!model.armed)
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 13)
        }
        .frame(width: 440)
        .background(Theme.pageShade)
        .background(Backdrop())
    }

    private func fact(_ title: String, _ text: String) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: 10) {
            Text(title).font(.system(size: 12, weight: .medium)).foregroundStyle(Theme.text)
                .frame(width: 92, alignment: .leading)
            Text(text).font(.system(size: 12)).foregroundStyle(Theme.muted)
                .fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: 0)
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 9)
    }

    /// The same 44-point box whatever is in it; a tile is sized to the plate of an
    /// app icon, so a site does not look a size larger than an app.
    @ViewBuilder private var icon: some View {
        if request.isSite {
            IconTile.matching("globe", box: 44)
        } else if let image = Self.appIcon(request) {
            Image(nsImage: image).resizable().frame(width: 44, height: 44)
        } else {
            IconTile.matching("app.dashed", box: 44, tint: Theme.muted)
        }
    }

    private static func appIcon(_ request: PromptRequest) -> NSImage? {
        if let path = request.path, FileManager.default.fileExists(atPath: path) {
            return NSWorkspace.shared.icon(forFile: path)
        }
        if let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: request.identifier) {
            return NSWorkspace.shared.icon(forFile: url.path)
        }
        return nil
    }
}

/// The app's icon, drawn here so the repository holds no binary artwork:
/// `CUAConsole --icon DIR` writes an iconset for `iconutil`.
enum AppIcon {
    static func write(iconset folder: String) -> Never {
        try? FileManager.default.createDirectory(atPath: folder, withIntermediateDirectories: true)
        let sizes = [(16, "16x16"), (32, "16x16@2x"), (32, "32x32"), (64, "32x32@2x"),
                     (128, "128x128"), (256, "128x128@2x"), (256, "256x256"), (512, "256x256@2x"),
                     (512, "512x512"), (1024, "512x512@2x")]
        for (pixels, name) in sizes {
            guard let data = png(pixels),
                  (try? data.write(to: URL(fileURLWithPath: "\(folder)/icon_\(name).png"))) != nil
            else { exit(1) }
        }
        exit(0)
    }

    /// A dark rounded square in the system's icon proportions. On it, the pointer an
    /// agent moves, inside a ring that is closed by a green light: the pointer goes
    /// where this app lets it.
    static func png(_ pixels: Int) -> Data? {
        guard let bitmap = NSBitmapImageRep(
            bitmapDataPlanes: nil, pixelsWide: pixels, pixelsHigh: pixels, bitsPerSample: 8,
            samplesPerPixel: 4, hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB,
            bytesPerRow: 0, bitsPerPixel: 0),
              let context = NSGraphicsContext(bitmapImageRep: bitmap) else { return nil }
        NSGraphicsContext.saveGraphicsState()
        defer { NSGraphicsContext.restoreGraphicsState() }
        NSGraphicsContext.current = context
        let drawing = context.cgContext
        // Drawn on a 1024 grid with the origin at the top left.
        drawing.translateBy(x: 0, y: CGFloat(pixels))
        drawing.scaleBy(x: CGFloat(pixels) / 1024, y: -CGFloat(pixels) / 1024)
        let space = CGColorSpaceCreateDeviceRGB()
        func colour(_ hex: UInt32, _ alpha: CGFloat = 1) -> CGColor {
            CGColor(colorSpace: space, components: [CGFloat((hex >> 16) & 0xff) / 255,
                                                    CGFloat((hex >> 8) & 0xff) / 255,
                                                    CGFloat(hex & 0xff) / 255, alpha])!
        }
        func gradient(_ top: UInt32, _ bottom: UInt32) -> CGGradient {
            CGGradient(colorsSpace: space, colors: [colour(top), colour(bottom)] as CFArray,
                       locations: [0, 1])!
        }

        let plate = CGRect(x: 100, y: 100, width: 824, height: 824)
        let shape = CGPath(roundedRect: plate, cornerWidth: 186, cornerHeight: 186, transform: nil)
        drawing.saveGState()
        drawing.setShadow(offset: CGSize(width: 0, height: -12 * CGFloat(pixels) / 1024),
                          blur: 28 * CGFloat(pixels) / 1024, color: colour(0x000000, 0.35))
        drawing.addPath(shape)
        drawing.setFillColor(colour(0x17171b))
        drawing.fillPath()
        drawing.restoreGState()
        drawing.saveGState()
        drawing.addPath(shape)
        drawing.clip()
        drawing.drawLinearGradient(gradient(0x30303a, 0x141418), start: CGPoint(x: 512, y: 100),
                                   end: CGPoint(x: 512, y: 924), options: [])
        drawing.restoreGState()
        // A hairline of light along the edge, so the plate reads on a dark Dock.
        drawing.addPath(CGPath(roundedRect: plate.insetBy(dx: 3, dy: 3), cornerWidth: 183,
                               cornerHeight: 183, transform: nil))
        drawing.setStrokeColor(colour(0xffffff, 0.10))
        drawing.setLineWidth(6)
        drawing.strokePath()

        // The ring, open at the lower right where the light sits.
        let centre = CGPoint(x: 512, y: 512)
        let radius: CGFloat = 292
        let light = CGPoint(x: centre.x + radius * cos(.pi / 4), y: centre.y + radius * sin(.pi / 4))
        let gap: CGFloat = .pi / 4 * 0.52
        drawing.addArc(center: centre, radius: radius, startAngle: .pi / 4 + gap,
                       endAngle: .pi / 4 - gap + 2 * .pi, clockwise: false)
        drawing.setStrokeColor(colour(0xa5b4fc, 0.34))
        drawing.setLineWidth(30)
        drawing.setLineCap(.round)
        drawing.strokePath()
        drawing.addEllipse(in: CGRect(x: light.x - 50, y: light.y - 50, width: 100, height: 100))
        drawing.setFillColor(colour(0x6fd99b))
        drawing.fillPath()

        // The pointer: the system arrow's outline, its corners rounded by a stroke.
        let unit: CGFloat = 23
        let origin = CGPoint(x: 392, y: 288)
        let outline: [(CGFloat, CGFloat)] = [(0, 0), (0, 16.5), (3.8, 12.9), (6.6, 19.4),
                                             (9.2, 18.3), (6.5, 11.9), (11.6, 11.9)]
        let pointer = CGMutablePath()
        for (index, point) in outline.enumerated() {
            let place = CGPoint(x: origin.x + point.0 * unit, y: origin.y + point.1 * unit)
            if index == 0 { pointer.move(to: place) } else { pointer.addLine(to: place) }
        }
        pointer.closeSubpath()
        let rounded = pointer.copy(strokingWithWidth: 30, lineCap: .round, lineJoin: .round,
                                   miterLimit: 10)
        drawing.saveGState()
        drawing.setShadow(offset: CGSize(width: 0, height: -10 * CGFloat(pixels) / 1024),
                          blur: 24 * CGFloat(pixels) / 1024, color: colour(0x000000, 0.45))
        drawing.addPath(pointer)
        drawing.addPath(rounded)
        drawing.setFillColor(colour(0xc7d2fe))
        drawing.fillPath(using: .winding)
        drawing.restoreGState()
        drawing.saveGState()
        drawing.addPath(pointer)
        drawing.addPath(rounded)
        drawing.clip(using: .winding)
        drawing.drawLinearGradient(gradient(0xeef1ff, 0x8f9af9), start: CGPoint(x: 392, y: 288),
                                   end: CGPoint(x: 620, y: 740), options: [])
        drawing.restoreGState()
        return bitmap.representation(using: .png, properties: [:])
    }
}
