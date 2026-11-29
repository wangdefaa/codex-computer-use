import AppKit
import SwiftUI

/// A line of news above a page: something is wrong, or worth knowing.
struct Notice: View {
    let symbol: String
    let tint: Color
    let text: String

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 9) {
            Image(systemName: symbol).font(.system(size: 12, weight: .medium)).foregroundStyle(tint)
            Text(text).font(Theme.body).foregroundStyle(Theme.text)
                .textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: 0)
        }
        .padding(.horizontal, 13)
        .padding(.vertical, 11)
        .background(tint.opacity(0.11), in: RoundedRectangle(cornerRadius: 11, style: .continuous))
    }
}

/// A titled block of a page: a small coloured title, a line about it, a card.
struct Panel<Content: View, Accessory: View>: View {
    let title: String
    var note: String = ""
    @ViewBuilder var accessory: () -> Accessory
    @ViewBuilder var content: () -> Content

    var body: some View {
        VStack(alignment: .leading, spacing: 9) {
            HStack(alignment: .center, spacing: 8) {
                Text(title).font(.system(size: 13, weight: .semibold)).foregroundStyle(Theme.accent)
                Spacer()
                accessory()
            }
            .frame(minHeight: 24)
            .padding(.horizontal, 2)
            if !note.isEmpty {
                Text(note).font(.system(size: 12)).foregroundStyle(Theme.muted)
                    .fixedSize(horizontal: false, vertical: true)
                    .padding(.horizontal, 2)
            }
            VStack(alignment: .leading, spacing: 0) { content() }
                .frame(maxWidth: .infinity, alignment: .leading)
                .card()
        }
    }
}

extension Panel where Accessory == EmptyView {
    init(title: String, note: String = "", @ViewBuilder content: @escaping () -> Content) {
        self.init(title: title, note: note, accessory: { EmptyView() }, content: content)
    }
}

extension View {
    /// The column every page is laid out in: as wide as the window leaves it, up to
    /// `Theme.pageWidth`, and in the middle of the page beyond that. The middle is
    /// that of the page less the room a scroller takes, whether or not this page has
    /// one showing, so the column is in one place on every page.
    @MainActor func pageColumn(bottom: CGFloat = 30, fillsHeight: Bool = false) -> some View {
        padding(.horizontal, Theme.pageMargin)
            .padding(.top, 44)
            .padding(.bottom, bottom)
            .frame(maxWidth: Theme.pageWidth + 2 * Theme.pageMargin,
                   maxHeight: fillsHeight ? .infinity : nil, alignment: .topLeading)
            .frame(maxWidth: .infinity)
            .padding(.trailing, Theme.scrollerWidth)
    }
}

/// A page that scrolls as a whole, in the column every page has.
struct PageScroll<Content: View>: View {
    var bottom: CGFloat = 30
    @ViewBuilder var content: () -> Content

    var body: some View {
        GeometryReader { page in
            ScrollView {
                content()
                    .pageColumn(bottom: bottom)
                    // Laid out for the whole page and kept to its left: a scroller,
                    // when one shows, narrows what the scroll view offers, and the
                    // column must not move for it. Only the room left for it is covered.
                    .frame(width: page.size.width)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
        }
    }
}

/// A scrolling page under its header.
struct SettingsPage<Content: View>: View {
    @Environment(Store.self) private var store
    let page: Page
    @ViewBuilder var content: () -> Content

    init(_ page: Page, @ViewBuilder content: @escaping () -> Content) {
        self.page = page
        self.content = content
    }

    var body: some View {
        // Room for the save bar, so the last row can be scrolled clear of it.
        PageScroll(bottom: store.saveBarShown ? 84 : 30) {
            VStack(alignment: .leading, spacing: 26) {
                PageHeader(page: page)
                content()
            }
        }
    }
}

struct EmptyRow: View {
    let text: String

    var body: some View {
        Text(text).font(Theme.body).foregroundStyle(Theme.muted)
            .padding(.horizontal, 14).padding(.vertical, 13)
    }
}

struct RowDivider: View {
    var body: some View {
        Rectangle().fill(Theme.line).frame(height: 0.5).padding(.leading, 14)
    }
}

/// One row of a list of apps: icon, name, and the entry as it is stored.
struct AppRow: View {
    let entry: String
    let app: InstalledApp?

    var body: some View {
        HStack(spacing: 11) {
            if let app {
                Image(nsImage: AppCatalog.icon(app)).resizable().frame(width: 26, height: 26)
            } else {
                IconTile(symbol: "app.dashed", size: 26, tint: Theme.muted)
            }
            VStack(alignment: .leading, spacing: 1) {
                Text(app?.name ?? entry).font(Theme.body).foregroundStyle(Theme.text)
                if app != nil {
                    Text(entry).font(.system(size: 11, design: .monospaced)).foregroundStyle(Theme.muted)
                } else {
                    Text(L("未在本机找到，按原样保留", "Not found on this Mac; kept as written"))
                        .font(.system(size: 11)).foregroundStyle(Theme.muted)
                }
            }
            Spacer(minLength: 0)
        }
    }
}

struct RemoveButton: View {
    let action: () -> Void

    var body: some View {
        Button(L("移除", "Remove"), action: action).buttonStyle(.quietDanger)
    }
}

/// A list of apps (bundle identifiers or names) with a picker to add to it.
struct AppListEditor: View {
    @Environment(Store.self) private var store
    let title: String
    let note: String
    let empty: String
    @Binding var entries: [String]
    @State private var picking = false

    var body: some View {
        Panel(title: title, note: note) {
            Button(L("添加…", "Add…")) { picking = true }.buttonStyle(.pill)
        } content: {
            if entries.isEmpty { EmptyRow(text: empty) }
            ForEach(Array(entries.enumerated()), id: \.element) { index, entry in
                if index > 0 { RowDivider() }
                HStack {
                    AppRow(entry: entry, app: store.app(for: entry))
                    RemoveButton { withAnimation(Motion.list) { entries.removeAll { $0 == entry } } }
                }
                .padding(.horizontal, 14)
                .padding(.vertical, 8)
                .transition(.opacity)
            }
        }
        .sheet(isPresented: $picking) {
            AppPicker(title: title, listed: entries) { chosen in
                withAnimation(Motion.list) {
                    entries += chosen.filter { new in
                        !entries.contains { $0.lowercased() == new.lowercased() }
                    }
                }
            }
        }
    }
}

/// Pick installed apps, or type an identifier for one that is not installed.
struct AppPicker: View {
    @Environment(Store.self) private var store
    @Environment(\.dismiss) private var dismiss
    let title: String
    let listed: [String]
    let add: ([String]) -> Void
    @State private var search = ""
    @State private var chosen: Set<String> = []
    @State private var typed = ""

    private var candidates: [InstalledApp] {
        let taken = Set(listed.map { $0.lowercased() })
        return store.installedApps.filter { app in
            !taken.contains(app.bundleID.lowercased()) && !taken.contains(app.name.lowercased())
                && (search.isEmpty || app.name.localizedCaseInsensitiveContains(search)
                    || app.bundleID.localizedCaseInsensitiveContains(search))
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text(title).font(.system(size: 15, weight: .semibold)).foregroundStyle(Theme.text)
            TextField(L("搜索应用", "Search apps"), text: $search).field()
            ScrollView {
                LazyVStack(spacing: 0) {
                    ForEach(candidates) { app in
                        let picked = chosen.contains(app.bundleID)
                        HStack(spacing: 10) {
                            Image(systemName: picked ? "checkmark.circle.fill" : "circle")
                                .font(.system(size: 15))
                                .foregroundStyle(picked ? Theme.accent : Theme.faint)
                            AppRow(entry: app.bundleID, app: app)
                        }
                        .padding(.horizontal, 12)
                        .padding(.vertical, 7)
                        .background(picked ? Theme.selection : Color.clear,
                                    in: RoundedRectangle(cornerRadius: 8, style: .continuous))
                        .contentShape(Rectangle())
                        .onTapGesture {
                            if picked { chosen.remove(app.bundleID) } else { chosen.insert(app.bundleID) }
                        }
                    }
                }
                .padding(4)
            }
            .frame(minHeight: 300)
            .background(Theme.inset, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
            TextField(L("或者直接填 bundle id / 应用名", "Or type a bundle id / app name"), text: $typed)
                .field()
            HStack {
                if !chosen.isEmpty {
                    Text(L("已选 \(chosen.count) 个", "\(chosen.count) chosen"))
                        .font(Theme.caption).foregroundStyle(Theme.muted)
                }
                Spacer()
                Button(L("取消", "Cancel")) { dismiss() }
                    .buttonStyle(.pillLarge).keyboardShortcut(.cancelAction)
                Button(L("添加", "Add")) {
                    let extra = typed.trimmingCharacters(in: .whitespacesAndNewlines)
                    add(store.installedApps.map(\.bundleID).filter(chosen.contains)
                        + (extra.isEmpty ? [] : [extra]))
                    dismiss()
                }
                .buttonStyle(PillButtonStyle(prominent: true, large: true))
                .keyboardShortcut(.defaultAction)
                .disabled(chosen.isEmpty && typed.trimmingCharacters(in: .whitespaces).isEmpty)
            }
        }
        .padding(20)
        .frame(width: 520, height: 540)
        .background(Theme.sheet)
    }
}

/// A list of sites with a field to add one.
struct HostListEditor: View {
    let title: String
    let note: String
    let empty: String
    let tint: Color
    @Binding var entries: [String]
    @State private var typed = ""

    var body: some View {
        Panel(title: title, note: note) {
            if entries.isEmpty { EmptyRow(text: empty) }
            ForEach(Array(entries.enumerated()), id: \.element) { index, host in
                if index > 0 { RowDivider() }
                HStack(spacing: 10) {
                    Circle().fill(tint).frame(width: 6, height: 6)
                    Text(host == "*" ? L("所有网站（*）", "Every site (*)") : host)
                        .font(host == "*" ? Theme.body : Theme.mono).foregroundStyle(Theme.text)
                    Spacer()
                    RemoveButton { withAnimation(Motion.list) { entries.removeAll { $0 == host } } }
                }
                .padding(.horizontal, 14)
                .padding(.vertical, 7)
                .transition(.opacity)
            }
            RowDivider()
            HStack(spacing: 8) {
                TextField(L("域名或网址，回车添加，如 github.com", "Host or URL, Return to add, e.g. github.com"),
                          text: $typed)
                    .textFieldStyle(.plain)
                    .font(Theme.body)
                    .onSubmit(addTyped)
                Button(L("添加", "Add"), action: addTyped)
                    .buttonStyle(.pill)
                    .disabled(hostPattern(typed).isEmpty)
            }
            .padding(.horizontal, 14)
            .padding(.vertical, 8)
        }
    }

    private func addTyped() {
        let host = hostPattern(typed)
        guard !host.isEmpty else { return }
        if !entries.contains(host) { withAnimation(Motion.list) { entries.append(host) } }
        typed = ""
    }
}

/// A row of a settings card: what it is on the left, the control on the right.
struct SettingRow<Control: View>: View {
    let title: String
    let note: String
    @ViewBuilder var control: () -> Control

    init(_ title: String, _ note: String = "", @ViewBuilder control: @escaping () -> Control) {
        self.title = title
        self.note = note
        self.control = control
    }

    var body: some View {
        HStack(spacing: 12) {
            VStack(alignment: .leading, spacing: 2) {
                Text(title).font(Theme.body).foregroundStyle(Theme.text)
                if !note.isEmpty {
                    Text(note).font(.system(size: 11.5)).foregroundStyle(Theme.muted)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            Spacer(minLength: 12)
            control()
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 10)
        .frame(minHeight: 44)
    }
}

/// A row that reports on one part: its name, where it is, and a dot with its state.
struct StateRow: View {
    let title: String
    var detail = ""
    /// False when `detail` is a sentence rather than a path.
    var path = true
    let state: String
    var tint = Theme.faint

    init(_ title: String, detail: String = "", path: Bool = true, state: String,
         tint: Color = Theme.faint) {
        self.title = title
        self.detail = detail
        self.path = path
        self.state = state
        self.tint = tint
    }

    var body: some View {
        HStack(spacing: 12) {
            VStack(alignment: .leading, spacing: 2) {
                Text(title).font(Theme.body).foregroundStyle(Theme.text)
                if !detail.isEmpty {
                    Text(detail)
                        .font(.system(size: path ? 11 : 11.5, design: path ? .monospaced : .default))
                        .foregroundStyle(Theme.muted)
                        .lineLimit(2).truncationMode(.middle)
                        .textSelection(.enabled)
                }
            }
            Spacer(minLength: 12)
            Tag(state, tint: tint)
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 10)
        .frame(minHeight: 44)
    }
}

/// A row that only reports: a name, and a value in the fixed-width face.
struct InfoRow: View {
    let title: String
    let value: String
    var on: Bool?

    init(_ title: String, _ value: String, on: Bool? = nil) {
        self.title = title
        self.value = value
        self.on = on
    }

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 12) {
            Text(title).font(Theme.body).foregroundStyle(Theme.text)
            Spacer(minLength: 16)
            HStack(spacing: 7) {
                if let on { StateDot(on: on) }
                Text(value).font(Theme.mono).foregroundStyle(Theme.text2).textSelection(.enabled)
                    .multilineTextAlignment(.trailing)
                    .lineLimit(3).truncationMode(.middle)
            }
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 11)
    }
}

struct NumberField: View {
    @Binding var value: Int
    let range: ClosedRange<Int>
    let unit: String

    var body: some View {
        HStack(spacing: 7) {
            TextField("", value: $value, format: .number.grouping(.never))
                .multilineTextAlignment(.trailing)
                .field()
                .font(Theme.mono)
                .frame(width: 68)
                .onChange(of: value) { _, new in
                    value = min(max(new, range.lowerBound), range.upperBound)
                }
            if !unit.isEmpty { Text(unit).font(.system(size: 12)).foregroundStyle(Theme.muted) }
        }
    }
}
