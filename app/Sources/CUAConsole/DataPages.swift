import AppKit
import SwiftUI

// MARK: activity

enum ActivityFilter: String, CaseIterable, Identifiable {
    case notable, actions, refused, decisions, all
    var id: String { rawValue }

    var title: String {
        switch self {
        case .notable: return L("重点", "Notable")
        case .actions: return L("动作", "Actions")
        case .refused: return L("被拒", "Refused")
        case .decisions: return L("审批与策略", "Approvals & Policy")
        case .all: return L("全部", "All")
        }
    }

    func shows(_ record: AuditRecord) -> Bool {
        switch self {
        case .notable: return record.event != "app_authorised" && record.event != "frontmost_window"
        case .actions: return record.kind == .action
        case .refused: return record.kind == .refused
        case .decisions: return record.kind == .approval || record.kind == .policy
        case .all: return true
        }
    }
}

struct ActivityView: View {
    @Environment(Store.self) private var store
    @State private var search = ""
    @State private var opened: AuditRecord.ID?

    private var shown: [AuditRecord] {
        let needle = search.lowercased()
        let filter = store.activityFilter
        return Array(store.records.lazy.filter { record in
            filter.shows(record) && (needle.isEmpty
                || record.subject.lowercased().contains(needle)
                || record.tool.lowercased().contains(needle)
                || record.detail.lowercased().contains(needle))
        }.prefix(5000))
    }

    var body: some View {
        @Bindable var store = store
        let shown = self.shown
        VStack(alignment: .leading, spacing: 0) {
            PageHeader(page: .activity)
            HStack(spacing: 12) {
                Segmented($store.activityFilter, ActivityFilter.allCases.map { ($0, $0.title) })
                Spacer()
                HStack(spacing: 6) {
                    Image(systemName: "magnifyingglass").font(.system(size: 11)).foregroundStyle(Theme.muted)
                    TextField(L("筛选应用、工具或原因", "Filter by app, tool or reason"), text: $search)
                        .textFieldStyle(.plain).font(Theme.body)
                }
                .padding(.horizontal, 9)
                .frame(width: 240, height: 26)
                .background(Theme.control, in: RoundedRectangle(cornerRadius: 7, style: .continuous))
            }
            .padding(.top, 22)
            .padding(.bottom, 14)
            if !store.saved.auditEnabled {
                Notice(symbol: "info.circle", tint: Theme.accent,
                       text: L("日志记录已关闭，下面是以前的记录。", "Logging is off; these are older records."))
                    .padding(.bottom, 14)
            }
            VStack(spacing: 0) {
                ActivityColumns(time: L("时间", "Time"), event: L("事件", "Event"), tool: L("工具", "Tool"),
                                target: L("对象", "Target"), detail: L("详情", "Detail"))
                    .font(.system(size: 11, weight: .medium))
                    .foregroundStyle(Theme.muted)
                    .padding(.horizontal, 14)
                    .frame(height: 32)
                Rectangle().fill(Theme.line).frame(height: 0.5)
                if shown.isEmpty {
                    Text(L("没有符合条件的记录", "No record matches")).font(Theme.body)
                        .foregroundStyle(Theme.muted)
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                } else {
                    ScrollView {
                        LazyVStack(spacing: 0) {
                            ForEach(shown) { record in
                                ActivityRow(record: record, open: opened == record.id) {
                                    opened = opened == record.id ? nil : record.id
                                }
                            }
                        }
                    }
                }
            }
            .frame(maxHeight: .infinity)
            .card()
            HStack {
                Text(L("\(shown.count) 条", "\(shown.count) records"))
                    .font(Theme.caption).foregroundStyle(Theme.muted)
                Spacer()
                Button(L("在访达中显示日志", "Show the Log in Finder")) {
                    NSWorkspace.shared.selectFile(store.auditPath, inFileViewerRootedAtPath: "")
                }
                .buttonStyle(.quiet)
            }
            .padding(.top, 8)
        }
        .pageColumn(bottom: 18, fillsHeight: true)
    }
}

/// The five columns of the log, for the heading and for every row.
struct ActivityColumns: View {
    let time: String
    let event: String
    let tool: String
    let target: String
    let detail: String
    var tint: Color?

    var body: some View {
        HStack(spacing: 12) {
            Text(time).frame(width: 132, alignment: .leading)
            HStack(spacing: 6) {
                if let tint { Circle().fill(tint).frame(width: 6, height: 6) }
                Text(event)
            }
            .frame(width: 92, alignment: .leading)
            Text(tool).frame(width: 128, alignment: .leading)
            Text(target).frame(width: 150, alignment: .leading)
            Text(detail).frame(maxWidth: .infinity, alignment: .leading)
        }
        .lineLimit(1)
    }
}

struct ActivityRow: View {
    @Environment(Store.self) private var store
    let record: AuditRecord
    let open: Bool
    let toggle: () -> Void
    @State private var hovering = false

    private static let clock: DateFormatter = {
        let formatter = DateFormatter()
        formatter.dateFormat = "MM-dd HH:mm:ss"
        return formatter
    }()

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 12) {
                Text(record.time.map(Self.clock.string(from:)) ?? "—")
                    .font(.system(size: 11.5, design: .monospaced)).foregroundStyle(Theme.muted)
                    .frame(width: 132, alignment: .leading)
                HStack(spacing: 6) {
                    Circle().fill(EventName.tint(record)).frame(width: 6, height: 6)
                    Text(EventName.title(record.event)).font(.system(size: 12))
                        .foregroundStyle(record.kind == .refused ? Theme.red : Theme.text)
                }
                .frame(width: 92, alignment: .leading)
                Text(record.tool).font(.system(size: 11.5, design: .monospaced))
                    .foregroundStyle(Theme.text2)
                    .frame(width: 128, alignment: .leading)
                Text(store.app(for: record.subject)?.name ?? record.subject)
                    .font(.system(size: 12)).foregroundStyle(Theme.text)
                    .frame(width: 150, alignment: .leading)
                Text(record.detail).font(.system(size: 12)).foregroundStyle(Theme.muted)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
            .lineLimit(1)
            .padding(.horizontal, 14)
            .frame(height: 34)
            if open {
                VStack(alignment: .leading, spacing: 4) {
                    if !record.subject.isEmpty {
                        Text(record.subject).font(Theme.mono).foregroundStyle(Theme.text2)
                    }
                    Text(record.detail.isEmpty ? L("这条记录没有更多内容", "Nothing more was logged") : record.detail)
                        .font(.system(size: 12)).foregroundStyle(Theme.text)
                        .fixedSize(horizontal: false, vertical: true)
                }
                .textSelection(.enabled)
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.horizontal, 12)
                .padding(.vertical, 10)
                .background(Theme.inset, in: RoundedRectangle(cornerRadius: 8, style: .continuous))
                .padding(.horizontal, 14)
                .padding(.bottom, 10)
            }
            Rectangle().fill(Theme.line).frame(height: 0.5).padding(.leading, 14)
        }
        .background(open ? Theme.selection : hovering ? Theme.hover : Color.clear)
        .contentShape(Rectangle())
        .onTapGesture(perform: toggle)
        .onHover { hovering = $0 }
    }
}

enum EventName {
    static func title(_ event: String) -> String {
        switch event {
        case "action": return L("动作", "Action")
        case "browser_action": return L("浏览器", "Browser")
        case "refused": return L("被拒", "Refused")
        case "approval": return L("审批", "Approval")
        case "approval_revoked": return L("撤销放行", "Revoked")
        case "allow_listed": return L("加入名单", "Listed")
        case "app_authorised": return L("放行", "Authorised")
        case "frontmost_window": return L("查前台", "Front window")
        case "policy_written": return L("策略已保存", "Policy saved")
        case "policy_reloaded": return L("策略已重读", "Policy reread")
        default: return event
        }
    }

    static func tint(_ record: AuditRecord) -> Color {
        switch record.kind {
        case .action: return record.event == "frontmost_window" ? Theme.faint : Theme.accent
        case .refused: return Theme.red
        case .approval:
            return record.event == "approval_revoked" ? Theme.amber : record.granted ? Theme.green : Theme.red
        case .policy: return record.event == "allow_listed" ? Theme.green : Theme.text2
        case .other: return Theme.faint
        }
    }
}

// MARK: screenshots

struct ScreenshotsView: View {
    @Environment(Store.self) private var store

    var body: some View {
        PageScroll {
            VStack(alignment: .leading, spacing: 0) {
                PageHeader(page: .screenshots)
                HStack {
                    Text(store.saved.screenshotsKeep == 0
                         ? L("共 \(store.screenshots.count) 张", "\(store.screenshots.count) kept")
                         : L("共 \(store.screenshots.count) 张，保留最近 \(store.saved.screenshotsKeep) 张", "\(store.screenshots.count) kept; the newest \(store.saved.screenshotsKeep) stay"))
                        .font(.system(size: 12)).foregroundStyle(Theme.muted)
                    Spacer()
                    Button(L("在访达中显示", "Show in Finder")) {
                        NSWorkspace.shared.open(URL(fileURLWithPath: store.screenshotsPath))
                    }
                    .buttonStyle(.pill)
                }
                .padding(.top, 22)
                .padding(.bottom, 16)
                if store.screenshots.isEmpty {
                    VStack(spacing: 8) {
                        Image(systemName: "photo.on.rectangle").font(.system(size: 26, weight: .light))
                            .foregroundStyle(Theme.faint)
                        Text(L("还没有截图", "No screenshots yet")).font(Theme.body).foregroundStyle(Theme.muted)
                    }
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 70)
                    .card()
                } else {
                    LazyVGrid(columns: [GridItem(.adaptive(minimum: 210), spacing: 14)], spacing: 14) {
                        ForEach(store.screenshots, id: \.self) { url in
                            ScreenshotCell(url: url)
                        }
                    }
                }
            }
        }
    }
}

struct ScreenshotCell: View {
    let url: URL
    @State private var image: NSImage?
    @State private var hovering = false

    /// `20261127-120257-096-get_app_state.jpg` -> "11-27 12:02:57"
    private var caption: String {
        let name = url.deletingPathExtension().lastPathComponent
        let digits = name.prefix(15)
        guard digits.count == 15, name.dropFirst(8).first == "-" else { return name }
        let day = digits.dropFirst(4).prefix(4), clock = digits.suffix(6)
        return "\(day.prefix(2))-\(day.suffix(2)) \(clock.prefix(2)):\(clock.dropFirst(2).prefix(2)):\(clock.suffix(2))"
    }

    /// `…-096-get_app_state.jpg` -> "get_app_state"
    private var tool: String {
        let parts = url.deletingPathExtension().lastPathComponent.split(separator: "-")
        return parts.count > 2 ? String(parts.last ?? "") : ""
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            ZStack {
                Theme.inset
                if let image {
                    Image(nsImage: image).resizable().scaledToFit()
                }
            }
            .frame(height: 140)
            HStack(spacing: 6) {
                Text(caption).font(.system(size: 11, design: .monospaced)).foregroundStyle(Theme.text2)
                Spacer(minLength: 0)
                Text(tool).font(.system(size: 10.5, design: .monospaced)).foregroundStyle(Theme.muted)
                    .lineLimit(1)
            }
            .padding(.horizontal, 11)
            .frame(height: 30)
        }
        .card(radius: 11)
        .opacity(hovering ? 0.85 : 1)
        .contentShape(Rectangle())
        .onTapGesture { NSWorkspace.shared.open(url) }
        .onHover { hovering = $0 }
        .help(url.lastPathComponent)
        .task(id: url) { image = await Self.thumbnail(url) }
    }

    private static func thumbnail(_ url: URL) async -> NSImage? {
        await Task.detached(priority: .utility) {
            guard let source = CGImageSourceCreateWithURL(url as CFURL, nil) else { return nil }
            let options: [CFString: Any] = [
                kCGImageSourceCreateThumbnailFromImageAlways: true,
                kCGImageSourceThumbnailMaxPixelSize: 640,
                kCGImageSourceCreateThumbnailWithTransform: true,
            ]
            guard let image = CGImageSourceCreateThumbnailAtIndex(source, 0, options as CFDictionary)
            else { return nil }
            return NSImage(cgImage: image, size: .zero)
        }.value
    }
}
