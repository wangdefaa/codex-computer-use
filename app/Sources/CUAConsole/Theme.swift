import AppKit
import SwiftUI

/// The look of the app: flat surfaces on a translucent window, one accent colour,
/// line icons, small radii. Every colour has a light and a dark value.
enum Theme {
    /// Set by the off-screen pictures, where there is no desktop to see through to.
    @MainActor static var flatBackdrop = false

    /// The widest a page's column gets, and the margin on either side of it.
    static let pageWidth: CGFloat = 960
    static let pageMargin: CGFloat = 30
    /// What a scroller that is always there (a mouse, or the setting) takes from the
    /// side of a page that scrolls; overlay scrollers take nothing.
    @MainActor static var scrollerWidth: CGFloat { Scrollers.shared.width }

    static func adaptive(light: NSColor, dark: NSColor) -> Color {
        Color(nsColor: NSColor(name: nil) { appearance in
            appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua ? dark : light
        })
    }

    private static func hex(_ value: UInt32, _ alpha: CGFloat = 1) -> NSColor {
        NSColor(srgbRed: CGFloat((value >> 16) & 0xFF) / 255, green: CGFloat((value >> 8) & 0xFF) / 255,
                blue: CGFloat(value & 0xFF) / 255, alpha: alpha)
    }

    private static func ink(_ lightAlpha: CGFloat, _ darkAlpha: CGFloat) -> Color {
        adaptive(light: NSColor(white: 0, alpha: lightAlpha), dark: NSColor(white: 1, alpha: darkAlpha))
    }

    /// The window where it is not translucent, and sheets.
    static let ground = adaptive(light: hex(0xF4F4F6), dark: hex(0x1A1A1E))
    static let sheet = adaptive(light: hex(0xFFFFFF), dark: hex(0x232327))
    /// A block of a page, laid over the window.
    static let card = adaptive(light: NSColor(white: 1, alpha: 0.72), dark: NSColor(white: 1, alpha: 0.055))
    /// What the page area adds over the sidebar's translucency.
    static let pageShade = adaptive(light: NSColor(white: 1, alpha: 0.34), dark: NSColor(white: 0, alpha: 0.2))
    static let line = ink(0.09, 0.08)
    static let control = ink(0.06, 0.09)
    static let controlHover = ink(0.1, 0.14)
    static let track = ink(0.06, 0.05)
    static let thumb = adaptive(light: NSColor(white: 1, alpha: 1), dark: NSColor(white: 1, alpha: 0.16))
    static let selection = ink(0.075, 0.1)
    static let hover = ink(0.04, 0.05)
    /// A well set into a card: a command, a log.
    static let inset = adaptive(light: NSColor(white: 0, alpha: 0.045), dark: NSColor(white: 0, alpha: 0.26))

    static let text = adaptive(light: hex(0x1C1C21), dark: hex(0xEDEDF1))
    static let text2 = adaptive(light: hex(0x4B4B53), dark: hex(0xB9B9C1))
    static let muted = adaptive(light: hex(0x85858D), dark: hex(0x9C9CA6))
    static let faint = adaptive(light: hex(0xB9B9C2), dark: hex(0x6E6E78))

    static let accent = adaptive(light: hex(0x4F46E5), dark: hex(0xA5B4FC))
    static let onAccent = adaptive(light: hex(0xFFFFFF), dark: hex(0x14142A))
    static let green = adaptive(light: hex(0x189A58), dark: hex(0x6FD99B))
    static let red = adaptive(light: hex(0xD64545), dark: hex(0xF28B82))
    static let amber = adaptive(light: hex(0xB45309), dark: hex(0xF2B544))

    static func access(_ access: ServiceAccess) -> Color {
        switch access {
        case .unknown: return faint
        case .granted: return green
        case .denied: return red
        }
    }

    static func mode(_ mode: String) -> Color {
        switch mode {
        case "ask": return accent
        case "open": return amber
        default: return green
        }
    }

    static func modeSymbol(_ mode: String) -> String {
        switch mode {
        case "ask": return "questionmark.bubble"
        case "open": return "lock.open"
        default: return "checkmark.shield"
        }
    }

    static func level(_ level: Attention.Level) -> Color {
        switch level {
        case .problem: return red
        case .warning: return amber
        case .info: return accent
        }
    }

    static func levelSymbol(_ level: Attention.Level) -> String {
        switch level {
        case .problem: return "xmark.octagon"
        case .warning: return "exclamationmark.triangle"
        case .info: return "info.circle"
        }
    }

    static let mono = Font.system(size: 12, design: .monospaced)
    static let body = Font.system(size: 13)
    static let caption = Font.system(size: 11.5)
}

/// How things move: briefly, and all of it decided here. With Reduce Motion on,
/// what would slide fades in place and what would glide jumps.
enum Motion {
    /// A page taking the place of another: it waits a moment for the one that
    /// leaves, so the two are never both there to be read through each other.
    static let page = Animation.easeOut(duration: 0.2).delay(0.05)
    /// How long the page that leaves takes to go.
    static let pageLeaving = Animation.easeOut(duration: 0.09)
    /// The mark of what is chosen, gliding to the next choice: a sidebar row, a segment.
    static let choice = Animation.spring(response: 0.3, dampingFraction: 0.86)
    /// The save bar coming up from the bottom of the page and going back.
    static let bar = Animation.spring(response: 0.38, dampingFraction: 0.84)
    /// A row joining or leaving a list.
    static let list = Animation.easeInOut(duration: 0.2)
    /// A state changing where it stands: a word, a tint, a dimmed block.
    static let state = Animation.easeInOut(duration: 0.18)
    /// One look for the other, light and dark: the window as it was fading off the
    /// window as it is. Nothing moves, so it is the same with Reduce Motion on.
    static let look = Animation.easeInOut(duration: 0.3)
    /// A picture that for some reason never got to fade is taken away after this long.
    static let lookAtMost: TimeInterval = 1
    /// How long the save bar says "saved" before it leaves.
    static let savedFor: TimeInterval = 1.5

    /// How far below its place a page starts.
    static let pageRise: CGFloat = 8
}

extension AnyTransition {
    /// One page for another: the old one is gone almost at once, the new one fades
    /// in while it comes up the last few points.
    static func pageTurn(still: Bool) -> AnyTransition {
        .asymmetric(
            insertion: still ? .opacity : .opacity.combined(with: .offset(y: Motion.pageRise)),
            removal: .opacity.animation(Motion.pageLeaving))
    }

    /// The save bar: up from under the edge, or with Reduce Motion just there.
    static func bar(still: Bool) -> AnyTransition {
        still ? .opacity : .move(edge: .bottom).combined(with: .opacity)
    }
}

/// The desktop, blurred, behind the whole window.
struct VisualEffect: NSViewRepresentable {
    var material: NSVisualEffectView.Material = .sidebar

    func makeNSView(context: Context) -> NSVisualEffectView {
        let view = NSVisualEffectView()
        view.blendingMode = .behindWindow
        view.state = .active
        view.material = material
        return view
    }

    func updateNSView(_ view: NSVisualEffectView, context: Context) {
        view.material = material
    }
}

struct Backdrop: View {
    var body: some View {
        if Theme.flatBackdrop {
            Theme.ground
        } else {
            VisualEffect()
        }
    }
}

/// A window as it looked, kept over the window while it takes its other look, and
/// faded away. The system does this for every window when its own setting changes;
/// when the setting is this app's, nothing does, and the change is a flash.
///
/// Where the window is translucent the picture is not: the desktop behind is not
/// the window's to draw, and the system paints the material's plain colour there.
@MainActor
@Observable
final class Veil {
    @ObservationIgnored private static let all = NSHashTable<Veil>.weakObjects()
    /// A view as large as what the veil covers, in the window it covers it in.
    @ObservationIgnored fileprivate weak var anchor: NSView? {
        didSet { if anchor != nil { Veil.all.add(self) } }
    }
    private(set) var picture: CGImage?

    /// Make `change` to how `application` looks, every window fading from how it
    /// looked before. A change that leaves the look as it was shows nothing, and
    /// leaves a fade that is under way alone.
    static func over(_ application: NSApplication, _ change: () -> Void) {
        let looks: [NSAppearance.Name] = [.aqua, .darkAqua]
        let before = application.effectiveAppearance.bestMatch(from: looks)
        let pictured = all.allObjects.map { ($0, $0.drawn()) }
        change()
        guard application.effectiveAppearance.bestMatch(from: looks) != before else { return }
        for (veil, picture) in pictured { veil.picture = picture }
        DispatchQueue.main.asyncAfter(deadline: .now() + Motion.lookAtMost) {
            for (veil, _) in pictured { veil.lift() }
        }
    }

    /// The picture is on screen, and under it the window in its new look: let it go.
    fileprivate func lift() {
        guard picture != nil else { return }
        withAnimation(Motion.look) { picture = nil }
    }

    /// What the veil covers, as its layers stand now; nothing for a window that is
    /// not shown. Drawn the way the off-screen pictures are (`cacheDisplay` has left
    /// text and controls out before), and in sRGB, which the colours are given in:
    /// laid back over the window, the picture is the window.
    private func drawn() -> CGImage? {
        guard let anchor, let window = anchor.window, window.isVisible, let content = window.contentView,
              let layer = content.layer, let colours = CGColorSpace(name: CGColorSpace.sRGB) else { return nil }
        let part = anchor.convert(anchor.bounds, to: content).intersection(content.bounds)
        let scale = window.backingScaleFactor
        guard part.width >= 1, part.height >= 1,
              let drawing = CGContext(data: nil, width: Int((part.width * scale).rounded()),
                                      height: Int((part.height * scale).rounded()), bitsPerComponent: 8,
                                      bytesPerRow: 0, space: colours,
                                      bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else { return nil }
        drawing.scaleBy(x: scale, y: scale)
        if content.isFlipped {
            drawing.translateBy(x: 0, y: part.height)
            drawing.scaleBy(x: 1, y: -1)
        }
        drawing.translateBy(x: -part.minX, y: -part.minY)
        layer.render(in: drawing)
        return drawing.makeImage()
    }
}

private struct VeilAnchor: NSViewRepresentable {
    let veil: Veil

    func makeNSView(context: Context) -> NSView {
        let view = NSView()
        veil.anchor = view
        return view
    }

    func updateNSView(_ view: NSView, context: Context) { veil.anchor = view }
}

private struct LookFade: ViewModifier {
    @State private var veil = Veil()

    func body(content: Content) -> some View {
        // Both to the window's edges, under a title bar too, so that the picture is
        // of just what it is laid over.
        content
            .background(VeilAnchor(veil: veil).ignoresSafeArea())
            .overlay {
                if let picture = veil.picture {
                    Image(decorative: picture, scale: 1)
                        .resizable()
                        .ignoresSafeArea()
                        .allowsHitTesting(false)
                        .transition(.opacity)
                        // Once this update is over: the picture is up and the window
                        // under it is drawn again, so the fade shows all of itself.
                        .onAppear { DispatchQueue.main.async { veil.lift() } }
                }
            }
    }
}

extension View {
    /// For all that a window shows: when the app changes between light and dark,
    /// the one fades into the other.
    func fadesBetweenLooks() -> some View { modifier(LookFade()) }
}

/// The room a scroller takes, kept where views can watch it: the system settles on a
/// style a moment after launch (it starts out saying "overlay" and corrects itself
/// once it has looked for a mouse), and the person can change it at any time.
@MainActor
@Observable
final class Scrollers {
    static let shared = Scrollers()
    private(set) var width = Scrollers.current

    private static var current: CGFloat {
        NSScroller.preferredScrollerStyle == .legacy
            ? NSScroller.scrollerWidth(for: .regular, scrollerStyle: .legacy) : 0
    }

    private init() {
        NotificationCenter.default.addObserver(
            forName: NSScroller.preferredScrollerStyleDidChangeNotification, object: nil, queue: .main
        ) { [weak self] _ in
            MainActor.assumeIsolated { self?.width = Scrollers.current }
        }
    }
}

/// Lets the window be dragged by any empty part of it, as it has no title bar.
struct WindowDrag: NSViewRepresentable {
    func makeNSView(context: Context) -> NSView {
        let view = NSView()
        DispatchQueue.main.async { view.window?.isMovableByWindowBackground = true }
        return view
    }

    func updateNSView(_ view: NSView, context: Context) {}
}

struct CardShape: ViewModifier {
    var tint: Color?
    var radius: CGFloat = 14

    func body(content: Content) -> some View {
        let shape = RoundedRectangle(cornerRadius: radius, style: .continuous)
        content
            .background {
                shape.fill(Theme.card)
                if let tint { shape.fill(tint.opacity(0.09)) }
            }
            .overlay { shape.strokeBorder(tint?.opacity(0.28) ?? Theme.line, lineWidth: 0.5) }
            .clipShape(shape)
    }
}

extension View {
    /// The flat rounded surface every block of a page sits on.
    func card(tint: Color? = nil, radius: CGFloat = 14) -> some View {
        modifier(CardShape(tint: tint, radius: radius))
    }
}

/// A small coloured mark and a word: a state, a kind, an expiry.
struct Tag: View {
    let text: String
    let tint: Color
    var symbol: String?

    init(_ text: String, tint: Color, symbol: String? = nil) {
        self.text = text
        self.tint = tint
        self.symbol = symbol
    }

    var body: some View {
        HStack(spacing: 5) {
            if let symbol {
                Image(systemName: symbol).font(.system(size: 10, weight: .semibold)).foregroundStyle(tint)
            } else {
                Circle().fill(tint).frame(width: 6, height: 6)
            }
            Text(text).font(Theme.caption).foregroundStyle(Theme.text2)
        }
        .fixedSize()
    }
}

/// A dot that says whether something is on.
struct StateDot: View {
    let on: Bool
    var tint: Color = Theme.green

    var body: some View {
        Circle().fill(on ? tint : Theme.faint).frame(width: 6, height: 6)
    }
}

// MARK: buttons

/// The small filled button for an action on a card.
struct PillButtonStyle: ButtonStyle {
    var prominent = false
    var large = false

    func makeBody(configuration: Configuration) -> some View {
        PillButton(configuration: configuration, prominent: prominent, large: large)
    }

    private struct PillButton: View {
        let configuration: Configuration
        let prominent: Bool
        let large: Bool
        @Environment(\.isEnabled) private var enabled
        @State private var hovering = false

        var body: some View {
            configuration.label
                .font(.system(size: large ? 13 : 12, weight: .medium))
                .lineLimit(1)
                .padding(.horizontal, large ? 14 : 10)
                .frame(height: large ? 30 : 24)
                .foregroundStyle(prominent ? Theme.onAccent : Theme.text)
                .background(prominent ? Theme.accent : (hovering || configuration.isPressed ? Theme.controlHover : Theme.control),
                            in: RoundedRectangle(cornerRadius: large ? 8 : 6.5, style: .continuous))
                .opacity(!enabled ? 0.4 : configuration.isPressed ? 0.75 : 1)
                .contentShape(Rectangle())
                .onHover { hovering = $0 }
        }
    }
}

/// A word that acts: grey until the pointer is on it.
struct QuietButtonStyle: ButtonStyle {
    var tint: Color?

    func makeBody(configuration: Configuration) -> some View {
        QuietButton(configuration: configuration, tint: tint)
    }

    private struct QuietButton: View {
        let configuration: Configuration
        let tint: Color?
        @Environment(\.isEnabled) private var enabled
        @State private var hovering = false

        var body: some View {
            configuration.label
                .font(.system(size: 12))
                .foregroundStyle(hovering ? (tint ?? Theme.text) : Theme.muted)
                .opacity(!enabled ? 0.4 : configuration.isPressed ? 0.6 : 1)
                .padding(.horizontal, 4)
                .frame(height: 24)
                .contentShape(Rectangle())
                .onHover { hovering = $0 }
        }
    }
}

extension ButtonStyle where Self == PillButtonStyle {
    static var pill: PillButtonStyle { PillButtonStyle() }
    static var pillProminent: PillButtonStyle { PillButtonStyle(prominent: true) }
    static var pillLarge: PillButtonStyle { PillButtonStyle(large: true) }
}

extension ButtonStyle where Self == QuietButtonStyle {
    static var quiet: QuietButtonStyle { QuietButtonStyle() }
    static var quietDanger: QuietButtonStyle { QuietButtonStyle(tint: Theme.red) }
}

// MARK: controls

/// A choice among a few, as segments with a thumb on the one chosen.
///
/// The control is one piece to the page it is on (`geometryGroup`): where it stands
/// is animated by whatever moves the page, and only what is inside it follows
/// `Motion.choice`. Without that, a choice that also moves the page (the sidebar's,
/// folding it) sent the labels one way and the track another until both settled.
struct Segmented<Value: Hashable>: View {
    @Environment(\.isEnabled) private var enabled
    @Environment(\.accessibilityReduceMotion) private var still
    @Binding var selection: Value
    let options: [(Value, String)]

    init(_ selection: Binding<Value>, _ options: [(Value, String)]) {
        _selection = selection
        self.options = options
    }

    var body: some View {
        HStack(spacing: 0) {
            ForEach(Array(options.enumerated()), id: \.offset) { index, option in
                let chosen = option.0 == selection
                Button { selection = option.0 } label: {
                    // As wide as its name in the heavier weight, chosen or not: choosing
                    // moves no segment.
                    Text(option.1).font(.system(size: 12, weight: .medium)).lineLimit(1).hidden()
                        .overlay {
                            Text(option.1)
                                .font(.system(size: 12, weight: chosen ? .medium : .regular))
                                .foregroundStyle(chosen ? Theme.text : Theme.muted)
                                .lineLimit(1)
                                .fixedSize()
                        }
                        .padding(.horizontal, 11)
                        .frame(height: 22)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .anchorPreference(key: SegmentFrames.self, value: .bounds) { [index: $0] }
            }
        }
        // One thumb, placed by where the chosen segment is inside the control: it
        // glides from one to the next, and has no place in the window to be left at.
        .backgroundPreferenceValue(SegmentFrames.self) { frames in
            GeometryReader { control in
                if let chosen = options.firstIndex(where: { $0.0 == selection }), let frame = frames[chosen] {
                    let place = control[frame]
                    RoundedRectangle(cornerRadius: 5.5, style: .continuous).fill(Theme.thumb)
                        .frame(width: place.width, height: place.height)
                        .offset(x: place.minX, y: place.minY)
                }
            }
        }
        .padding(2)
        .background(Theme.track, in: RoundedRectangle(cornerRadius: 7.5, style: .continuous))
        .opacity(enabled ? 1 : 0.45)
        .fixedSize()
        .animation(still ? nil : Motion.choice, value: selection)
        .geometryGroup()
    }
}

/// Where each segment of a `Segmented` is, by its place in the row.
private struct SegmentFrames: PreferenceKey {
    static var defaultValue: [Int: Anchor<CGRect>] { [:] }

    static func reduce(value: inout [Int: Anchor<CGRect>], nextValue: () -> [Int: Anchor<CGRect>]) {
        value.merge(nextValue()) { _, later in later }
    }
}

/// A field without a bezel, on the same surface as a button.
struct FieldShape: ViewModifier {
    func body(content: Content) -> some View {
        content
            .textFieldStyle(.plain)
            .font(Theme.body)
            .padding(.horizontal, 9)
            .frame(height: 26)
            .background(Theme.control, in: RoundedRectangle(cornerRadius: 7, style: .continuous))
    }
}

extension View {
    func field() -> some View { modifier(FieldShape()) }
}

// MARK: page furniture

/// The top of a page: its name, large.
struct PageHeader: View {
    let page: Page

    var body: some View {
        Text(page.title).font(.system(size: 26, weight: .semibold)).foregroundStyle(Theme.text)
            .frame(maxWidth: .infinity, alignment: .leading)
    }
}

/// A neutral tile with a line icon, where an app icon would otherwise be.
struct IconTile: View {
    let symbol: String
    var size: CGFloat = 26
    var tint: Color = Theme.text2
    /// The box the tile sits in the middle of, when it stands beside app icons: an
    /// app's icon is drawn with a margin inside its own box, so a tile that filled
    /// the same box would look a size larger than the icon next to it.
    var box: CGFloat?

    /// The part of an app icon's box its plate takes (824 of 1024).
    static let plate: CGFloat = 0.82

    /// A tile that reads as the same size as an app icon drawn `box` points wide.
    static func matching(_ symbol: String, box: CGFloat, tint: Color = Theme.text2) -> IconTile {
        IconTile(symbol: symbol, size: (box * plate).rounded(), tint: tint, box: box)
    }

    var body: some View {
        RoundedRectangle(cornerRadius: size * 0.26, style: .continuous)
            .fill(Theme.control)
            .frame(width: size, height: size)
            .overlay {
                Image(systemName: symbol).font(.system(size: size * 0.46, weight: .regular))
                    .foregroundStyle(tint)
            }
            .frame(width: box ?? size, height: box ?? size)
    }
}

/// A command to be copied into a terminal. It is shown, never run from here.
struct CommandBlock: View {
    let text: String
    @State private var copied = false

    var body: some View {
        HStack(alignment: .top, spacing: 10) {
            Text(text)
                .font(Theme.mono)
                .foregroundStyle(Theme.text2)
                .textSelection(.enabled)
                .fixedSize(horizontal: false, vertical: true)
                .frame(maxWidth: .infinity, alignment: .leading)
            Button(copied ? L("已复制", "Copied") : L("复制", "Copy")) {
                NSPasteboard.general.clearContents()
                NSPasteboard.general.setString(text, forType: .string)
                copied = true
                Task {
                    try? await Task.sleep(for: .seconds(1.5))
                    copied = false
                }
            }
            .buttonStyle(.quiet)
            .frame(height: 16)
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 10)
        .background(Theme.inset, in: RoundedRectangle(cornerRadius: 9, style: .continuous))
    }
}
