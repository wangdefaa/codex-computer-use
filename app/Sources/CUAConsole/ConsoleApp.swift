import AppKit
import SwiftUI

@main
enum Main {
    static func main() {
        let arguments = CommandLine.arguments
        if arguments.count >= 2, arguments[1] == "--http-command" {
            Headless.httpCommand(Array(arguments.dropFirst(2)))
        }
        // The engine's approval dialog: answer one question on stdout and leave.
        if arguments.contains("--approve") { ApprovalPrompt.run() }
        if arguments.contains("--selftest") { Headless.selftest() }
        if let flag = arguments.firstIndex(of: "--snapshot"), flag + 1 < arguments.count {
            Headless.snapshot(into: arguments[flag + 1])
        }
        if let flag = arguments.firstIndex(of: "--motion"), flag + 1 < arguments.count {
            Headless.motion(into: arguments[flag + 1])
        }
        if let flag = arguments.firstIndex(of: "--icon"), flag + 1 < arguments.count {
            AppIcon.write(iconset: arguments[flag + 1])
        }
        if let flag = arguments.firstIndex(of: "--pip-probe"), flag + 1 < arguments.count {
            let app = arguments.dropFirst(flag + 2).first { !$0.hasPrefix("-") }
            let style = arguments.first { $0.hasPrefix("--style=") }
                .flatMap { CapturePlan.Style(rawValue: String($0.dropFirst("--style=".count))) }
            PictureInPicture.probe(into: arguments[flag + 1], app: app,
                                   keepFrame: arguments.contains("--frame"), style: style ?? CapturePlan.style)
        }
        if let flag = arguments.firstIndex(of: "--pip-look"), flag + 1 < arguments.count {
            PictureInPicture.look(into: arguments[flag + 1])
        }
        if arguments.contains("--http-command") { Headless.httpCommand([]) }
        ConsoleApp.main()
    }
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    /// The menu bar item stays when the window is closed.
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { false }

    func applicationDidFinishLaunching(_ notification: Notification) {
        Preferences.repair()
        Preferences.applyAppearance()
        // The window is not up yet. With the icon following it, wait for it rather
        // than leave the Dock now and come straight back.
        if Preferences.dockIconMode == .window {
            DispatchQueue.main.asyncAfter(deadline: .now() + 1) { Preferences.applyDockIcon() }
        } else {
            Preferences.applyDockIcon()
        }
        let center = NotificationCenter.default
        for name in [NSWindow.didBecomeKeyNotification, NSWindow.didBecomeMainNotification,
                     NSWindow.didDeminiaturizeNotification] {
            center.addObserver(forName: name, object: nil, queue: .main) { _ in
                MainActor.assumeIsolated { Preferences.applyDockIcon() }
            }
        }
        center.addObserver(forName: NSWindow.willCloseNotification, object: nil, queue: .main) { note in
            let closing = note.object as? NSWindow
            MainActor.assumeIsolated { Preferences.applyDockIcon(closing: closing) }
        }
    }

    /// Opened again from Finder or Spotlight with no window (and, with the Dock icon
    /// following the window, no icon either): bring the window back.
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool { true }
}

struct ConsoleApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var delegate
    @State private var store = Store()
    @AppStorage(Preferences.menuBarIcon, store: Preferences.store) private var menuBarIcon = true
    @AppStorage(Preferences.sidebarCollapsed, store: Preferences.store) private var collapsed = false

    var body: some Scene {
        Window("CUA Console", id: "main") {
            RootView()
                .environment(store)
                .frame(minWidth: 820, minHeight: 620)
                .onAppear { store.start() }
        }
        // No title bar: the sidebar runs to the top and the window is one surface.
        .windowStyle(.hiddenTitleBar)
        .defaultSize(width: 1100, height: 740)
        .commands {
            CommandGroup(replacing: .saveItem) {
                Button(L("保存策略", "Save Policy")) { store.requestSave() }
                    .keyboardShortcut("s")
                    .disabled(!store.unsaved)
            }
            CommandGroup(replacing: .appSettings) {
                OpenPageButton(title: L("设置…", "Settings…"), page: .settings)
                    .environment(store)
                    .keyboardShortcut(",")
            }
            CommandGroup(replacing: .sidebar) {
                Button(collapsed ? L("展开侧边栏", "Expand Sidebar") : L("收起侧边栏", "Collapse Sidebar")) {
                    collapsed.toggle()
                }
                .keyboardShortcut("s", modifiers: [.command, .control])
            }
        }
        MenuBarExtra(isInserted: $menuBarIcon) {
            MenuContent().environment(store)
        } label: {
            Image(systemName: store.saved.mode == "open" ? "cursorarrow.rays" : "cursorarrow.click.2")
        }
    }
}

/// A menu command that brings the window forward on one of its pages.
struct OpenPageButton: View {
    @Environment(Store.self) private var store
    @Environment(\.openWindow) private var openWindow
    let title: String
    let page: Page

    var body: some View {
        Button(title) {
            store.start()
            store.page = page
            openWindow(id: "main")
            NSApp.activate(ignoringOtherApps: true)
        }
    }
}

struct MenuContent: View {
    @Environment(Store.self) private var store

    var body: some View {
        Text(L("权限模式：", "Mode: ") + ModeChoice.title(store.saved.mode))
        if store.unsaved { Text(L("有未保存的更改", "Unsaved changes")) }
        if !store.recentRefusals.isEmpty {
            Text(L("24 小时内拒绝了 \(store.recentRefusals.count) 次",
                   "\(store.recentRefusals.count) refused in the last 24 hours"))
        }
        Divider()
        OpenPageButton(title: L("打开控制台…", "Open Console…"), page: .overview)
        OpenPageButton(title: L("应用…", "Apps…"), page: .permissions)
        OpenPageButton(title: L("日志…", "Activity…"), page: .activity)
        OpenPageButton(title: L("设置…", "Settings…"), page: .settings)
        Divider()
        Button(L("退出", "Quit")) { NSApp.terminate(nil) }
    }
}

enum Page: String, CaseIterable, Identifiable {
    case overview, permissions, sites, activity, screenshots, runtime, status, http, guide, settings
    var id: String { rawValue }

    struct Group: Identifiable {
        let title: String
        let pages: [Page]
        var id: String { title }
    }

    static let groups = [
        Group(title: "", pages: [.overview]),
        Group(title: L("权限", "Permissions"), pages: [.permissions, .sites]),
        Group(title: L("记录", "Records"), pages: [.activity, .screenshots]),
        Group(title: L("系统", "System"), pages: [.runtime, .status, .http, .guide, .settings]),
    ]

    var title: String {
        switch self {
        case .overview: return L("总览", "Overview")
        case .permissions: return L("应用", "Apps")
        case .sites: return L("网站", "Sites")
        case .activity: return L("日志", "Activity")
        case .screenshots: return L("截图", "Screenshots")
        case .runtime: return L("运行时", "Runtime")
        case .status: return L("状态", "Status")
        case .http: return "HTTP"
        case .guide: return L("说明", "Guide")
        case .settings: return L("设置", "Settings")
        }
    }

    /// Line icons, in the text colour: the sidebar has no colour of its own.
    var symbol: String {
        switch self {
        case .overview: return "square.grid.2x2"
        case .permissions: return "macwindow"
        case .sites: return "globe"
        case .activity: return "list.bullet.rectangle"
        case .screenshots: return "photo.on.rectangle"
        case .runtime: return "shippingbox"
        case .status: return "waveform.path.ecg"
        case .http: return "dot.radiowaves.left.and.right"
        case .guide: return "book"
        case .settings: return "gearshape"
        }
    }
}

/// The pages, by name; collapsed, by icon alone in a rail as wide as the window's
/// three buttons need.
///
/// Folding is one layout that changes its width, not two layouts swapped: the icons
/// keep one column in both states and every label stays where it is and fades, so
/// nothing in the sidebar moves; only its edge does, under `motion` (applied by
/// `RootView`, which also moves the page and holds the button that folds it).
struct Sidebar: View {
    @Environment(Store.self) private var store
    @Environment(\.accessibilityReduceMotion) private var still
    /// The one mark behind the page in view; it glides to the next page's row.
    @Namespace private var marks
    @Binding var collapsed: Bool

    static let width: CGFloat = 204
    static let railWidth: CGFloat = 68
    /// From the sidebar's padding to an icon's 20pt box: the box's middle is the rail's.
    static let iconInset: CGFloat = 14
    /// The fold button's corner in the window: beside the close, minimise and zoom
    /// buttons (the last ends about 59pt in) and level with them, where Mac apps
    /// keep it. Past the rail's edge, so it is the same spot folded or not.
    static let toggleOrigin = CGPoint(x: 74, y: 1)
    static let motion = Animation.spring(response: 0.34, dampingFraction: 0.9)

    var body: some View {
        VStack(alignment: .leading, spacing: 1) {
            // Clear of the window's close, minimise and zoom buttons.
            Color.clear.frame(height: 44)
            ForEach(Page.groups) { group in
                if !group.title.isEmpty { SidebarHeading(title: group.title, compact: collapsed) }
                ForEach(group.pages) { page in
                    SidebarItem(page: page, selected: store.page == page, compact: collapsed, marks: marks) {
                        store.page = page
                    }
                }
            }
            Spacer(minLength: 12)
            SidebarFooter(compact: collapsed)
        }
        .padding(.horizontal, 10)
        .padding(.bottom, 10)
        .frame(width: collapsed ? Self.railWidth : Self.width, alignment: .leading)
        .clipped()
        .animation(still ? nil : Motion.choice, value: store.page)
    }
}

struct SidebarToggle: View {
    let collapsed: Bool
    let action: () -> Void
    @State private var hovering = false

    var body: some View {
        Button(action: action) {
            Image(systemName: "sidebar.left")
                .font(.system(size: 14, weight: .regular))
                .foregroundStyle(hovering ? Theme.text : Theme.muted)
                .frame(width: 30, height: 26)
                .background(hovering ? Theme.hover : Color.clear,
                            in: RoundedRectangle(cornerRadius: 7, style: .continuous))
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { hovering = $0 }
        .help(collapsed ? L("展开侧边栏（⌃⌘S）", "Expand the sidebar (⌃⌘S)")
                        : L("收起侧边栏（⌃⌘S）", "Collapse the sidebar (⌃⌘S)"))
    }
}

/// A group's name; collapsed, a short rule in its place.
struct SidebarHeading: View {
    let title: String
    let compact: Bool

    var body: some View {
        ZStack(alignment: .leading) {
            Text(title)
                .font(.system(size: 11, weight: .medium))
                .kerning(0.4)
                .foregroundStyle(Theme.muted)
                .fixedSize()
                .padding(.leading, 15)
                .opacity(compact ? 0 : 1)
            Rectangle().fill(Theme.line)
                .frame(width: 22, height: 0.5)
                .frame(maxWidth: .infinity)
                .opacity(compact ? 1 : 0)
        }
        .frame(minWidth: 0, maxWidth: .infinity, alignment: .leading)
        .frame(height: 14)
        .padding(.top, compact ? 2 : 16)
        .padding(.bottom, compact ? 1 : 5)
    }
}

struct SidebarItem: View {
    let page: Page
    let selected: Bool
    var compact = false
    let marks: Namespace.ID
    let choose: () -> Void
    @State private var hovering = false

    var body: some View {
        Button(action: choose) {
            HStack(spacing: 9) {
                Image(systemName: page.symbol)
                    .font(.system(size: 14, weight: .regular))
                    .frame(width: 20)
                    .foregroundStyle(selected ? Theme.text : Theme.text2)
                Text(page.title)
                    .font(.system(size: 13, weight: selected ? .semibold : .medium))
                    .foregroundStyle(selected ? Theme.text : Theme.text2)
                    .fixedSize()
                    .opacity(compact ? 0 : 1)
            }
            // The icon sits where the middle of the rail is, expanded or not; collapsed,
            // the label keeps its place past the edge, where the sidebar clips it.
            .padding(.leading, Sidebar.iconInset)
            .frame(minWidth: 0, maxWidth: .infinity, alignment: .leading)
            .frame(height: 31)
            .background {
                let shape = RoundedRectangle(cornerRadius: 8, style: .continuous)
                if selected {
                    shape.fill(Theme.selection).matchedGeometryEffect(id: "selection", in: marks)
                } else if hovering {
                    shape.fill(Theme.hover)
                }
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { hovering = $0 }
        .help(compact ? page.title : "")
    }
}

/// The mode in force, always in sight, and how many things want attention.
struct SidebarFooter: View {
    @Environment(Store.self) private var store
    var compact = false

    var body: some View {
        let mode = store.saved.mode
        let waiting = store.attention.filter { $0.level != .info }.count
        VStack(alignment: .leading, spacing: 2) {
            Rectangle().fill(Theme.line).frame(height: 0.5).padding(.horizontal, compact ? 13 : 0)
                .padding(.bottom, 4)
            Button { store.page = .permissions } label: {
                HStack(spacing: 16) {
                    Circle().fill(waiting > 0 && compact ? Theme.amber : Theme.mode(mode))
                        .frame(width: 6, height: 6)
                    Text(ModeChoice.title(mode)).font(.system(size: 12)).foregroundStyle(Theme.text2)
                        .fixedSize()
                        .opacity(compact ? 0 : 1)
                    Spacer(minLength: 0)
                    if waiting > 0 {
                        Text("\(waiting)")
                            .font(.system(size: 10.5, weight: .semibold)).monospacedDigit()
                            .foregroundStyle(Theme.amber)
                            .padding(.horizontal, 6).frame(height: 16)
                            .background(Theme.amber.opacity(0.16), in: Capsule())
                            .fixedSize()
                            .opacity(compact ? 0 : 1)
                    }
                }
                .padding(.leading, Sidebar.iconInset + 7)
                .padding(.trailing, 9)
                .frame(minWidth: 0, maxWidth: .infinity, alignment: .leading)
                .frame(height: 26)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .help(compact
                  ? L("权限模式：\(ModeChoice.title(mode))", "Mode: \(ModeChoice.title(mode))")
                    + (waiting > 0 ? L("；有 \(waiting) 件事要处理", "; \(waiting) to look at") : "")
                  : L("当前权限模式", "The mode in force"))
        }
    }
}

struct RootView: View {
    @Environment(Store.self) private var store
    @AppStorage(Preferences.sidebarCollapsed, store: Preferences.store) private var collapsed = false

    var body: some View {
        @Bindable var store = store
        HStack(spacing: 0) {
            Sidebar(collapsed: $collapsed)
            PageArea(page: store.page)
                .background(Theme.pageShade)
        }
        // Whoever changes the setting (the toggle, the menu, the settings page), the
        // sidebar and the page beside it move together.
        .animation(Sidebar.motion, value: collapsed)
        // The toggle belongs to the window, not to the sidebar: it stays put while the
        // sidebar's edge passes under it, so it can be clicked again where it is.
        .overlay(alignment: .topLeading) {
            SidebarToggle(collapsed: collapsed) { collapsed.toggle() }
                .padding(.leading, Sidebar.toggleOrigin.x)
                .padding(.top, Sidebar.toggleOrigin.y)
        }
        .overlay(alignment: .topLeading) {
            if Theme.flatBackdrop { WindowButtonsStandIn() }
        }
        .background(Backdrop())
        .background(WindowDrag())
        .ignoresSafeArea()
        .fadesBetweenLooks()
        .confirmationDialog(L("改成「全部放行」？", "Switch to Open?"),
                            isPresented: $store.confirmingOpenMode) {
            Button(L("全部放行", "Allow Everything"), role: .destructive) {
                Task { await store.save() }
            }
        } message: {
            Text(L("禁止名单以外的应用和网站都不再询问。", "Nothing outside the deny lists is asked about any more."))
        }
    }
}

/// The page in view, and what stays where it is while pages change under it: the
/// save bar.
struct PageArea: View {
    @Environment(Store.self) private var store
    @Environment(\.accessibilityReduceMotion) private var still
    let page: Page

    var body: some View {
        // One page over the other while they change, not side by side.
        ZStack {
            PageView(page: page)
                .id(page)
                .transition(.pageTurn(still: still))
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .animation(Motion.page, value: page)
        .overlay(alignment: .bottom) {
            if store.saveBarShown {
                SaveBar().padding(.bottom, 16).transition(.bar(still: still))
            }
        }
        // The bar, and the room the page under it makes for it.
        .animation(Motion.bar, value: store.saveBarShown)
        .clipped()
    }
}

/// One page with what every page shares: the engine notice.
struct PageView: View {
    @Environment(Store.self) private var store
    let page: Page

    var body: some View {
        VStack(spacing: 0) {
            if let error = store.startupError, page != .status, page != .overview {
                Notice(symbol: "exclamationmark.triangle", tint: Theme.amber, text: error)
                    .pageColumn(bottom: -24)
            }
            switch page {
            case .overview: OverviewView()
            case .permissions: PermissionsView()
            case .sites: SitesView()
            case .activity: ActivityView()
            case .screenshots: ScreenshotsView()
            case .runtime: RuntimeView()
            case .status: StatusView()
            case .http: HTTPView()
            case .guide: GuideView()
            case .settings: PreferencesView()
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
    }
}

/// Floats over the bottom of a page while an edit waits to be saved, and for a
/// moment after it was, to say so.
struct SaveBar: View {
    @Environment(Store.self) private var store

    /// What the bar is saying. An edit made while it still says "saved" is an edit
    /// waiting again.
    enum Saying: Equatable { case failed, waiting, saved }

    static func saying(error: Bool, unsaved: Bool) -> Saying {
        error ? .failed : unsaved ? .waiting : .saved
    }

    var body: some View {
        let saying = Self.saying(error: store.saveError != nil, unsaved: store.unsaved)
        HStack(spacing: 10) {
            // The mark and the line each change in their own place: one fades as the
            // next comes, and the tick of a save arrives with a little spring.
            ZStack {
                switch saying {
                case .failed:
                    Image(systemName: "xmark.octagon").foregroundStyle(Theme.red).transition(.opacity)
                case .waiting:
                    Circle().fill(Theme.amber).frame(width: 6, height: 6).transition(.opacity)
                case .saved:
                    Image(systemName: "checkmark.circle.fill")
                        .font(.system(size: 13, weight: .semibold)).foregroundStyle(Theme.green)
                        .transition(.scale(scale: 0.4).combined(with: .opacity).animation(Motion.choice))
                }
            }
            .frame(width: 16)
            ZStack(alignment: .leading) {
                switch saying {
                case .failed:
                    Text(store.saveError ?? "").font(.system(size: 12)).foregroundStyle(Theme.text)
                        .lineLimit(2).help(store.saveError ?? "")
                        .transition(.opacity)
                case .waiting:
                    Text(L("有未保存的更改，保存后对下一次调用生效",
                           "Unsaved changes. Once saved they apply to the next call"))
                        .font(.system(size: 12)).foregroundStyle(Theme.text2)
                        .transition(.opacity)
                case .saved:
                    Text(L("已保存，对下一次调用生效", "Saved. It applies to the next call"))
                        .font(.system(size: 12)).foregroundStyle(Theme.text2)
                        .transition(.opacity)
                }
            }
            Spacer(minLength: 16)
            if saying != .saved {
                HStack(spacing: 12) {
                    Button(L("还原", "Revert")) { store.revert() }
                        .buttonStyle(.pill)
                        .disabled(!store.unsaved)
                    Button(store.saving ? L("保存中…", "Saving…") : L("保存", "Save")) { store.requestSave() }
                        .buttonStyle(.pillProminent)
                        .disabled(!store.unsaved || store.saving)
                }
                .transition(.opacity)
            }
        }
        .animation(Motion.state, value: saying)
        .padding(.leading, 12)
        .padding(.trailing, 10)
        .frame(height: 44)
        .frame(maxWidth: 560)
        .background(.regularMaterial, in: RoundedRectangle(cornerRadius: 13, style: .continuous))
        .overlay(RoundedRectangle(cornerRadius: 13, style: .continuous).strokeBorder(Theme.line, lineWidth: 0.5))
        .shadow(color: .black.opacity(0.25), radius: 16, y: 6)
        .padding(.horizontal, 30)
    }
}
