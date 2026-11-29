import SwiftUI

enum ModeChoice {
    static func title(_ mode: String) -> String {
        switch mode {
        case "ask": return L("每次询问", "Ask")
        case "open": return L("全部放行", "Open")
        default: return L("仅白名单", "Allowlist")
        }
    }

    static func note(_ mode: String) -> String {
        switch mode {
        case "ask":
            return L("名单以外的，弹窗问你", "Anything not listed is asked about")
        case "open":
            return L("禁止名单以外全部放行", "Everything off the deny lists is allowed")
        default:
            return L("只放行名单上的", "Only what is listed is allowed")
        }
    }
}

struct PolicyErrorNotice: View {
    @Environment(Store.self) private var store
    let error: String
    @State private var confirming = false

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            Notice(symbol: "xmark.octagon", tint: Theme.red,
                   text: L("策略文件无法使用，修好之前所有工具都会被拒绝：",
                           "The policy file cannot be used. Every tool is refused until it is fixed: ") + error)
            HStack(spacing: 8) {
                Button(L("在访达中显示文件", "Show the File in Finder")) {
                    NSWorkspace.shared.selectFile(store.policyPath, inFileViewerRootedAtPath: "")
                }
                Button(L("用默认策略覆盖…", "Replace with the Defaults…")) { confirming = true }
            }
            .buttonStyle(.pill)
        }
        .confirmationDialog(L("用默认策略覆盖现有文件？", "Replace the file with the default policy?"),
                            isPresented: $confirming) {
            Button(L("覆盖", "Replace"), role: .destructive) { Task { await store.resetPolicy() } }
        } message: {
            Text(L("默认策略是「仅白名单」，名单为空。现有文件的内容会丢失。",
                   "The default is Allowlist with empty lists. What the file holds now is lost."))
        }
    }
}

struct PermissionsView: View {
    @Environment(Store.self) private var store

    var body: some View {
        @Bindable var store = store
        SettingsPage(.permissions) {
            if let error = store.policyError { PolicyErrorNotice(error: error) }
            ModePanel()
            AppListEditor(
                title: L("允许的应用", "Allowed Apps"),
                note: "",
                empty: L("还没有允许任何应用", "No app is allowed yet"),
                entries: $store.draft.allow)
            RememberedPanel(sites: false)
            AppListEditor(
                title: L("禁止的应用", "Denied Apps"),
                note: L("优先于允许名单", "Wins over the allow list"),
                empty: L("没有禁止的应用", "No app is denied"),
                entries: $store.draft.deny)
            AppListEditor(
                title: L("不截图的应用", "Apps Without Screenshots"),
                note: L("只回传文字，不回传截图", "Text only, never a screenshot"),
                empty: L("所有应用都会回传截图", "Every app returns screenshots"),
                entries: $store.draft.screenDeny)
        }
    }
}

/// The three modes as one choice, with what the chosen one means under it.
struct ModePanel: View {
    @Environment(Store.self) private var store

    var body: some View {
        @Bindable var store = store
        let mode = store.draft.mode
        Panel(title: L("权限模式", "Mode")) {
            HStack(alignment: .top, spacing: 14) {
                Image(systemName: Theme.modeSymbol(mode))
                    .font(.system(size: 18, weight: .regular))
                    .foregroundStyle(Theme.mode(mode))
                    .frame(width: 24, height: 24)
                VStack(alignment: .leading, spacing: 3) {
                    HStack(spacing: 7) {
                        Text(ModeChoice.title(mode)).font(.system(size: 14, weight: .semibold))
                            .foregroundStyle(Theme.text)
                        Text(mode).font(.system(size: 11, design: .monospaced)).foregroundStyle(Theme.muted)
                    }
                    Text(ModeChoice.note(mode)).font(.system(size: 12)).foregroundStyle(Theme.muted)
                        .fixedSize(horizontal: false, vertical: true)
                }
                Spacer(minLength: 12)
                Segmented($store.draft.mode, PolicyDraft.modes.map { ($0, ModeChoice.title($0)) })
            }
            .padding(.horizontal, 14)
            .padding(.vertical, 13)
            // The icon and the words change where they stand.
            .contentTransition(.opacity)
            .animation(Motion.state, value: mode)
        }
    }
}

/// What the user allowed for a while from the approval dialog, under the list it is
/// the short-lived relative of: apps on the Apps page, sites on the Sites page.
///
/// "Always allow" is not here: the engine writes that straight onto the list. The
/// one exception is an answer it could not write there (a policy file it could not
/// change), which it remembers instead; such a row can be moved onto the list here.
struct RememberedPanel: View {
    @Environment(Store.self) private var store
    let sites: Bool
    @State private var confirming = false

    private var rows: [Approval] { store.approvals.filter { $0.isSite == sites } }

    var body: some View {
        let rows = self.rows
        if !rows.isEmpty || store.saved.mode == "ask" || store.draft.mode == "ask" {
            Panel(title: L("临时放行", "Allowed for a While"), note: note) {
                Button(L("全部撤销…", "Revoke All…")) { confirming = true }
                    .buttonStyle(.quietDanger)
                    .disabled(rows.isEmpty)
            } content: {
                if rows.isEmpty {
                    EmptyRow(text: store.saved.approvalsPersist
                             ? L("没有生效中的临时放行", "Nothing is allowed for a while right now")
                             : L("「记住回答」已关闭", "Remember answers is off"))
                }
                ForEach(Array(rows.enumerated()), id: \.element.id) { index, approval in
                    if index > 0 { RowDivider() }
                    RememberedRow(approval: approval)
                }
            }
            .confirmationDialog(L("撤销这里的全部临时放行？", "Revoke everything listed here?"),
                                isPresented: $confirming) {
                Button(L("全部撤销", "Revoke All"), role: .destructive) {
                    Task { await store.revoke(rows.map(\.key)) }
                }
            } message: {
                Text(L("下次用到时重新询问。", "They are asked about again next time."))
            }
        }
    }

    private var note: String {
        if !store.saved.approvalsPersist {
            return L("「记住回答」已关闭，放行只在当次会话内有效。", "Remember answers is off: a yes lasts only for the session that asked.")
        }
        let length = store.saved.approvalsMinutes % 60 == 0
            ? L("\(store.saved.approvalsMinutes / 60) 小时", "\(store.saved.approvalsMinutes / 60) h")
            : L("\(store.saved.approvalsMinutes) 分钟", "\(store.saved.approvalsMinutes) min")
        return sites
            ? L("弹窗里选「允许 \(length)」的网站，到点失效。", "Sites allowed for \(length) from the dialog.")
            : L("弹窗里选「允许 \(length)」的应用，到点失效。", "Apps allowed for \(length) from the dialog.")
    }
}

struct RememberedRow: View {
    @Environment(Store.self) private var store
    let approval: Approval

    var body: some View {
        let expiry = approval.expiry
        HStack(spacing: 12) {
            if approval.isSite {
                Circle().fill(approval.level == "write" ? Theme.green : Theme.accent)
                    .frame(width: 6, height: 6)
                Text(approval.target).font(Theme.mono).foregroundStyle(Theme.text)
                Text(approval.level == "write" ? L("可操作", "Drive") : L("只读", "Read"))
                    .font(Theme.caption).foregroundStyle(Theme.muted)
                Spacer(minLength: 8)
            } else {
                AppRow(entry: approval.target, app: store.app(for: approval.target))
            }
            Tag(expiry.text, tint: !expiry.live ? Theme.faint : approval.always ? Theme.green : Theme.accent,
                symbol: expiry.symbol)
            if store.listed(approval) {
                Text(L("已在名单上", "On the list")).font(Theme.caption).foregroundStyle(Theme.faint)
            } else {
                Button(L("加入名单", "Add to the List")) {
                    Task { await store.promote(approval) }
                }
                .buttonStyle(.pill)
                .disabled(store.policyError != nil || (approval.isSite && approval.target.unicodeScalars.contains("*")))
                .help(L("写进名单，立即生效", "Put it on the list, effective at once"))
            }
            Button(L("撤销", "Revoke")) { Task { await store.revoke([approval.key]) } }
                .buttonStyle(.quietDanger)
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 8)
    }
}

struct SitesView: View {
    @Environment(Store.self) private var store

    var body: some View {
        @Bindable var store = store
        SettingsPage(.sites) {
            if let error = store.policyError { PolicyErrorNotice(error: error) }
            Panel(title: L("总开关", "Master Switch"),
                  note: L("域名包含它的子域名，* 表示全部。", "A host covers its subdomains; * covers every site.")) {
                SettingRow(L("浏览器工具", "Browser tools")) {
                    Segmented($store.draft.browserOff, [(true, L("关闭", "Off")), (false, L("开启", "On"))])
                }
            }
            Group {
                HostListEditor(
                    title: L("可以读取的网站", "Sites That May Be Read"),
                    note: L("可以读页面文字", "Their page text may be read"),
                    empty: L("没有只读网站", "No read-only site"),
                    tint: Theme.accent, entries: $store.draft.browserRead)
                HostListEditor(
                    title: L("可以操作的网站", "Sites That May Be Driven"),
                    note: L("可以点击和跳转，也可以读", "May be clicked and navigated, and read"),
                    empty: L("没有可操作的网站", "No site may be driven"),
                    tint: Theme.green, entries: $store.draft.browserWrite)
                RememberedPanel(sites: true)
                HostListEditor(
                    title: L("禁止的网站", "Denied Sites"),
                    note: L("优先级最高。把浏览器当应用操作时也管用", "This wins, also when the browser is driven as an app"),
                    empty: L("没有禁止的网站", "No site is denied"),
                    tint: Theme.red, entries: $store.draft.browserDeny)
            }
            .disabled(store.draft.browserOff)
            .opacity(store.draft.browserOff ? 0.45 : 1)
            .animation(Motion.state, value: store.draft.browserOff)
        }
    }
}
