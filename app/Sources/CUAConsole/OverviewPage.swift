import AppKit
import SwiftUI

/// The page the app opens on: the mode in force, the counts, what needs a look.
struct OverviewView: View {
    @Environment(Store.self) private var store

    var body: some View {
        SettingsPage(.overview) {
            Summary()
            AttentionList()
            HStack(alignment: .top, spacing: 18) {
                RefusalsPanel()
                SystemPanel()
            }
        }
        .task {
            while !Task.isCancelled {
                await store.reloadStatus()
                try? await Task.sleep(for: .seconds(5))
            }
        }
    }
}

/// One card: the mode in words, then the four numbers that describe the policy.
struct Summary: View {
    @Environment(Store.self) private var store

    var body: some View {
        let mode = store.saved.mode
        VStack(spacing: 0) {
            HStack(alignment: .top, spacing: 14) {
                Image(systemName: Theme.modeSymbol(mode))
                    .font(.system(size: 22, weight: .regular))
                    .foregroundStyle(Theme.mode(mode))
                    .frame(width: 30, height: 30)
                VStack(alignment: .leading, spacing: 4) {
                    HStack(spacing: 10) {
                        Text(ModeChoice.title(mode)).font(.system(size: 17, weight: .semibold))
                            .foregroundStyle(Theme.text)
                        if store.unsaved { Tag(L("有未保存的更改", "Unsaved changes"), tint: Theme.amber) }
                    }
                    Text(ModeChoice.note(mode)).font(Theme.body).foregroundStyle(Theme.muted)
                        .fixedSize(horizontal: false, vertical: true)
                }
                Spacer(minLength: 12)
                Button(L("更改", "Change")) { store.page = .permissions }.buttonStyle(.pill)
            }
            .padding(18)
            Rectangle().fill(Theme.line).frame(height: 0.5)
            HStack(spacing: 0) {
                Figure(value: "\(store.saved.allow.count)", title: L("允许的应用", "Allowed apps"),
                       page: .permissions)
                rule
                Figure(value: store.saved.browserOff ? L("关", "Off")
                            : "\(store.saved.browserRead.count + store.saved.browserWrite.count)",
                       title: store.saved.browserOff ? L("浏览器工具", "Browser tools")
                                                     : L("放行的网站", "Sites let in"),
                       page: .sites)
                rule
                Figure(value: "\(store.approvals.filter(\.active).count)",
                       title: L("临时放行", "Allowed for a while"), page: .permissions)
                rule
                Figure(value: "\(store.recentRefusals.count)", title: L("24 小时内被拒", "Refused in 24 h"),
                       page: .activity, filter: .refused,
                       tint: store.recentRefusals.isEmpty ? nil : Theme.red)
            }
        }
        .card()
    }

    private var rule: some View {
        Rectangle().fill(Theme.line).frame(width: 0.5).padding(.vertical, 14)
    }
}

/// A number and what it counts; the whole of it leads to the page behind it.
struct Figure: View {
    @Environment(Store.self) private var store
    let value: String
    let title: String
    let page: Page
    var filter: ActivityFilter?
    var tint: Color?
    @State private var hovering = false

    var body: some View {
        Button {
            if let filter { store.activityFilter = filter }
            store.page = page
        } label: {
            VStack(alignment: .leading, spacing: 3) {
                Text(value)
                    .font(.system(size: 24, weight: .semibold, design: .rounded)).monospacedDigit()
                    .foregroundStyle(tint ?? Theme.text)
                HStack(spacing: 3) {
                    Text(title).font(.system(size: 12)).foregroundStyle(Theme.muted).lineLimit(1)
                    Image(systemName: "chevron.right").font(.system(size: 8, weight: .bold))
                        .foregroundStyle(Theme.faint).opacity(hovering ? 1 : 0)
                }
            }
            .padding(.horizontal, 18)
            .padding(.vertical, 14)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(hovering ? Theme.hover : Color.clear)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { hovering = $0 }
    }
}

/// What needs a look. Nothing is drawn when nothing does.
struct AttentionList: View {
    @Environment(Store.self) private var store

    var body: some View {
        let items = store.attention
        if items.isEmpty {
            HStack(spacing: 8) {
                Circle().fill(Theme.green).frame(width: 6, height: 6)
                Text(L("没有需要处理的事项", "Nothing needs your attention"))
                    .font(.system(size: 12)).foregroundStyle(Theme.muted)
            }
            .padding(.horizontal, 4)
            .padding(.top, -12)
        } else {
            VStack(alignment: .leading, spacing: 0) {
                ForEach(Array(items.enumerated()), id: \.element.id) { index, item in
                    if index > 0 { RowDivider() }
                    HStack(alignment: .firstTextBaseline, spacing: 10) {
                        Image(systemName: Theme.levelSymbol(item.level))
                            .font(.system(size: 12, weight: .medium))
                            .foregroundStyle(Theme.level(item.level))
                        Text(item.text).font(Theme.body).foregroundStyle(Theme.text)
                            .fixedSize(horizontal: false, vertical: true)
                            .textSelection(.enabled)
                        Spacer(minLength: 8)
                        if let page = item.page {
                            Button(L("去处理", "Open")) { store.page = page }.buttonStyle(.pill)
                        }
                    }
                    .padding(.horizontal, 14)
                    .padding(.vertical, 10)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .card(tint: items.first.map { Theme.level($0.level) })
        }
    }
}

struct RefusalsPanel: View {
    @Environment(Store.self) private var store

    var body: some View {
        let refused = store.records.lazy.filter { $0.kind == .refused }.prefix(5)
        Panel(title: L("最近被拒", "Recently Refused")) {
            Button(L("全部日志", "All Activity")) {
                store.activityFilter = .refused
                store.page = .activity
            }
            .buttonStyle(.quiet)
        } content: {
            if refused.isEmpty {
                EmptyRow(text: L("还没有被拒绝的调用", "No call has been refused"))
            }
            ForEach(Array(refused.enumerated()), id: \.element.id) { index, record in
                if index > 0 { RowDivider() }
                HStack(alignment: .top, spacing: 11) {
                    if record.isSite {
                        IconTile(symbol: "globe", size: 24)
                    } else if let app = store.app(for: record.subject) {
                        Image(nsImage: AppCatalog.icon(app)).resizable().frame(width: 24, height: 24)
                    } else {
                        IconTile(symbol: "app.dashed", size: 24, tint: Theme.muted)
                    }
                    VStack(alignment: .leading, spacing: 2) {
                        HStack(spacing: 7) {
                            Text(record.subject.isEmpty ? record.tool
                                 : (store.app(for: record.subject)?.name ?? record.subject))
                                .font(.system(size: 13, weight: .medium)).foregroundStyle(Theme.text)
                                .lineLimit(1)
                            Text(record.tool).font(.system(size: 11, design: .monospaced))
                                .foregroundStyle(Theme.muted).lineLimit(1)
                            Spacer(minLength: 4)
                            Text(record.time.map(Self.ago) ?? "").font(.system(size: 11))
                                .foregroundStyle(Theme.faint)
                        }
                        Text(record.detail).font(.system(size: 11.5)).foregroundStyle(Theme.muted)
                            .lineLimit(2).help(record.detail)
                    }
                }
                .padding(.horizontal, 14)
                .padding(.vertical, 9)
            }
        }
        .frame(maxWidth: .infinity, alignment: .topLeading)
    }

    private static func ago(_ date: Date) -> String {
        let formatter = RelativeDateTimeFormatter()
        formatter.unitsStyle = .short
        return formatter.localizedString(for: date, relativeTo: Date())
    }
}

/// The parts Computer Use runs on, each with a dot.
struct SystemPanel: View {
    @Environment(Store.self) private var store

    var body: some View {
        Panel(title: L("系统", "System")) {
            Button(L("详情", "Details")) { store.page = .status }.buttonStyle(.quiet)
        } content: {
            line(L("引擎", "Engine"), on: store.engine != nil,
                 store.engine == nil ? L("不可用", "Unavailable")
                    : (store.engine?.location.bundled ?? false)
                        ? L("内置 \(store.engineVersion)", "Built in, \(store.engineVersion)")
                        : L("外部 \(store.engineVersion)", "External, \(store.engineVersion)"))
            RowDivider()
            line(L("运行时", "Runtime"), on: store.runtime?.installed ?? false,
                 store.runtime.map { $0.installed ? $0.serviceVersion : L("未安装", "Not installed") } ?? "—")
            RowDivider()
            line(L("服务", "Service"), on: store.serviceRunning,
                 store.serviceRunning ? L("运行中", "Running") : L("空闲，调用时启动", "Idle; starts on a call"))
            RowDivider()
            line(L("授权弹窗", "Approval dialog"), on: store.drawsApprovals, tint: Theme.accent,
                 store.approvalPending ? L("正在等你回答", "Waiting for you")
                    : store.drawsApprovals ? L("由本 app 显示", "Shown by this app")
                                           : L("系统对话框", "System dialog"))
        }
        .frame(width: 290, alignment: .topLeading)
    }

    private func line(_ title: String, on: Bool, tint: Color = Theme.green, _ value: String) -> some View {
        HStack(spacing: 9) {
            StateDot(on: on, tint: tint)
            Text(title).font(Theme.body).foregroundStyle(Theme.text)
            Spacer(minLength: 8)
            Text(value).font(.system(size: 12)).foregroundStyle(Theme.muted)
                .lineLimit(1).truncationMode(.middle)
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 10)
    }
}
