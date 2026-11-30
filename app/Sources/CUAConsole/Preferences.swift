import AppKit
import SwiftUI

/// How the app itself shows up: kept in the user's defaults, never in the policy.
/// Nothing here changes what Computer Use may do.
enum Preferences {
    static let sidebarCollapsed = "sidebarCollapsed"
    static let dockIcon = "dockIcon"
    static let menuBarIcon = "showMenuBarIcon"
    static let appearance = "appearance"
    /// What `dockIcon` was before it had three answers: a flag.
    private static let legacyDockIcon = "showDockIcon"

    /// When the app is in the Dock: never, always, or while it has a window.
    enum DockIcon: String, CaseIterable {
        case hidden, shown, window

        func shows(windowOpen: Bool) -> Bool {
            switch self {
            case .hidden: return false
            case .shown: return true
            case .window: return windowOpen
            }
        }
    }

    /// Light, dark, or whichever the Mac is in.
    enum Appearance: String, CaseIterable {
        case system, light, dark

        /// What the app is told to look like; nil leaves it to the system.
        var forced: NSAppearance? {
            switch self {
            case .system: return nil
            case .light: return NSAppearance(named: .aqua)
            case .dark: return NSAppearance(named: .darkAqua)
            }
        }
    }

    /// The user's defaults; pictures are drawn against an empty set instead, so they
    /// do not depend on how the person running them has the app arranged.
    @MainActor static var store = UserDefaults.standard

    @MainActor static var dockIconMode: DockIcon {
        DockIcon(rawValue: store.string(forKey: dockIcon) ?? "") ?? .shown
    }
    @MainActor static var showsMenuBarIcon: Bool {
        store.object(forKey: menuBarIcon) == nil ? true : store.bool(forKey: menuBarIcon)
    }
    @MainActor static var appearanceMode: Appearance {
        Appearance(rawValue: store.string(forKey: appearance) ?? "") ?? .system
    }

    /// For every window of the process: the main one, the floating ones, and the
    /// approval dialog, which is this app started again and reads the same setting.
    /// `fading` is for a change made while the windows are open: they fade to it.
    @MainActor static func applyAppearance(to application: NSApplication? = nil, fading: Bool = false) {
        let application: NSApplication = application ?? NSApp
        let look = appearanceMode.forced
        guard fading else { return application.appearance = look }
        Veil.over(application) { application.appearance = look }
    }

    /// Carry the old flag over, and keep a way back to a closed window: any answer
    /// but "shown" leaves the Dock empty at some point, so it needs the menu bar icon.
    @MainActor static func repair() {
        if store.object(forKey: dockIcon) == nil, store.object(forKey: legacyDockIcon) != nil {
            store.set((store.bool(forKey: legacyDockIcon) ? DockIcon.shown : .hidden).rawValue, forKey: dockIcon)
        }
        store.removeObject(forKey: legacyDockIcon)
        if dockIconMode != .shown && !showsMenuBarIcon { store.set(DockIcon.shown.rawValue, forKey: dockIcon) }
    }

    /// The app's own windows a person would call a window: not the menu bar item's,
    /// not a floating panel. One that is minimised still counts, it is in the Dock.
    @MainActor static func openWindows(besides closing: NSWindow? = nil) -> [NSWindow] {
        NSApp.windows.filter {
            $0 !== closing && !($0 is NSPanel) && $0.styleMask.contains(.titled)
                && ($0.isVisible || $0.isMiniaturized)
        }
    }

    /// Put the Dock icon where the setting says. Entering or leaving the Dock takes
    /// the app out of the foreground, so it is brought back in front afterwards,
    /// with its window; not when the change is the last window closing, which is
    /// the person leaving the app.
    @MainActor static func applyDockIcon(closing: NSWindow? = nil) {
        let windows = openWindows(besides: closing)
        let wanted: NSApplication.ActivationPolicy =
            dockIconMode.shows(windowOpen: !windows.isEmpty) ? .regular : .accessory
        guard NSApp.activationPolicy() != wanted else { return }
        NSApp.setActivationPolicy(wanted)
        guard closing == nil || !windows.isEmpty else { return }
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.15) {
            NSApp.activate(ignoringOtherApps: true)
            openWindows().first { $0.isVisible && $0.canBecomeKey }?.makeKeyAndOrderFront(nil)
        }
    }
}

/// Everything that is a setting rather than a list: how the engine asks and what it
/// keeps (policy fields, saved with the rest of the policy), and how this app shows
/// up (preferences, in effect at once).
struct PreferencesView: View {
    @Environment(Store.self) private var store
    @AppStorage(Preferences.sidebarCollapsed, store: Preferences.store) private var collapsed = false
    @AppStorage(Preferences.dockIcon, store: Preferences.store) private var dock = Preferences.DockIcon.shown
    @AppStorage(Preferences.menuBarIcon, store: Preferences.store) private var menuBar = true
    @AppStorage(PiP.enabled, store: Preferences.store) private var pip = false
    @AppStorage(Preferences.appearance, store: Preferences.store) private var appearance = Preferences.Appearance.system

    var body: some View {
        @Bindable var store = store
        SettingsPage(.settings) {
            if let error = store.policyError { PolicyErrorNotice(error: error) }
            Panel(title: L("询问", "Asking")) {
                SettingRow(L("无人应答视为拒绝", "No answer means no"),
                           L("10–600 秒", "10–600 seconds")) {
                    NumberField(value: $store.draft.approvalsTimeout, range: 10...600,
                                unit: L("秒", "s"))
                }
                RowDivider()
                SettingRow(L("临时放行的时长", "A temporary yes lasts"),
                           L("1–1440 分钟", "1–1440 minutes")) {
                    NumberField(value: $store.draft.approvalsMinutes, range: 1...1440,
                                unit: L("分钟", "min"))
                }
                RowDivider()
                SettingRow(L("记住回答", "Remember answers"),
                           L("关闭后，放行只在当次会话内有效", "Off: a yes lasts only for the session that asked")) {
                    Segmented($store.draft.approvalsPersist, [(false, L("关闭", "Off")), (true, L("开启", "On"))])
                }
            }
            Panel(title: L("截图与日志", "Screenshots and Log")) {
                SettingRow(L("截图回传", "Screenshots")) {
                    Segmented($store.draft.screenshots,
                              [("image", L("图片", "Image")), ("text", L("文字", "Text")),
                               ("both", L("都给", "Both")), ("off", L("不截", "Off"))])
                }
                RowDivider()
                SettingRow(L("命令行截图保留张数", "CLI screenshots to keep"),
                           L("0 表示不清理", "0 keeps every one")) {
                    NumberField(value: $store.draft.screenshotsKeep, range: 0...100000,
                                unit: L("张", ""))
                }
                RowDivider()
                SettingRow(L("记录日志", "Keep the log"),
                           L("打字内容只记长度，网页只记域名", "Typed text is logged by length, pages by host")) {
                    Segmented($store.draft.auditEnabled, [(false, L("关闭", "Off")), (true, L("开启", "On"))])
                }
            }
            Panel(title: L("画中画", "Picture in Picture"),
                  note: pip && !store.saved.auditEnabled
                      ? L("要开着「记录日志」：操作的是哪个应用，是从日志里知道的。",
                          "Needs the log on: which app is being worked on is read from it.") : "") {
                SettingRow(L("实时画面", "Live picture"),
                           L("操作后台窗口时，用浮窗显示它", "A floating window shows a window worked on in the background")) {
                    Segmented($pip, [(false, L("关闭", "Off")), (true, L("开启", "On"))])
                }
                if pip {
                    RowDivider()
                    if store.pip.access {
                        SettingRow(L("试一下", "Try it"),
                                   store.pip.trouble.isEmpty
                                       ? L("显示本窗口后面那个窗口，10 秒后收起", "Shows the window behind this one for 10 seconds")
                                       : store.pip.trouble) {
                            Button(L("显示", "Show")) { store.pip.preview() }.buttonStyle(.pill)
                        }
                    } else {
                        SettingRow(L("需要屏幕录制权限", "Needs Screen Recording"),
                                   L("给 CUA Console 打开后，重新打开本应用", "Allow CUA Console, then reopen this app")) {
                            Button(L("打开系统设置", "Open System Settings")) {
                                Grant.open(.screenRecording, for: [Grant.console()])
                            }
                                .buttonStyle(.pill)
                        }
                    }
                }
            }
            Panel(title: L("界面", "Interface")) {
                SettingRow(L("外观", "Appearance")) {
                    Segmented($appearance, [(.system, L("跟随系统", "System")), (.light, L("浅色", "Light")),
                                            (.dark, L("深色", "Dark"))])
                }
                RowDivider()
                SettingRow(L("侧边栏", "Sidebar"), "⌃⌘S") {
                    Segmented($collapsed, [(true, L("收起", "Collapsed")), (false, L("展开", "Expanded"))])
                }
                RowDivider()
                SettingRow(L("程序坞图标", "Dock icon"),
                           L("跟随窗口：窗口开着才显示", "With the window: only while a window is open")) {
                    Segmented($dock, [(.hidden, L("隐藏", "Hidden")), (.shown, L("显示", "Shown")),
                                      (.window, L("跟随窗口", "With the Window"))])
                        .disabled(!menuBar)
                }
                RowDivider()
                SettingRow(L("菜单栏图标", "Menu bar icon"),
                           L("程序坞图标一直显示时才能隐藏", "Can be hidden only while the Dock icon always shows")) {
                    Segmented($menuBar, [(false, L("隐藏", "Hidden")), (true, L("显示", "Shown"))])
                        .disabled(dock != .shown)
                }
            }
        }
        .onChange(of: dock) { Preferences.applyDockIcon() }
        // After this update: a window is pictured as it stands, which in the middle
        // of an update it does not.
        .onChange(of: appearance) { DispatchQueue.main.async { Preferences.applyAppearance(fading: true) } }
        .onChange(of: pip) { store.pip.refresh(asking: pip) }
        .onAppear { store.pip.refresh() }
    }
}
