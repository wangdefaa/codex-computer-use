import AppKit
import SwiftUI

/// The OpenAI runtime: which copy is in use, what the feed offers, replacing it.
///
/// The app carries none of it and never downloads or copies a byte itself. Each
/// button calls `CUAEngine`'s runtime action (`Vendor.fetch`, `install`, `restore`),
/// which checks OpenAI's signatures before it swaps anything and keeps the runtime
/// it replaced.
struct RuntimeView: View {
    @Environment(Store.self) private var store
    @State private var installing: Release?
    @State private var confirmingCopy = false
    @State private var confirmingRestore = false

    private var busy: Bool { store.job?.running ?? false }

    var body: some View {
        SettingsPage(.runtime) {
            current
            if let job = store.job { JobPanel(job: job) }
            releases
            Text(L("OpenAI 的组件，只从 OpenAI 的发布源下载，不随本 app 分发。", "OpenAI's components, downloaded from OpenAI's own feed only; this app does not carry them."))
                .font(Theme.caption).foregroundStyle(Theme.muted)
                .fixedSize(horizontal: false, vertical: true)
                .padding(.horizontal, 2)
        }
        .task { await store.reloadRuntime() }
        .confirmationDialog(
            L("安装 Codex \(installing?.version ?? "") 的运行时？", "Install the runtime of Codex \(installing?.version ?? "")?"),
            isPresented: Binding(get: { installing != nil }, set: { if !$0 { installing = nil } }),
            presenting: installing
        ) { release in
            Button(L("下载并安装", "Download and Install")) { Task { await store.install(release) } }
        } message: { release in
            Text(replaceWarning(L("将下载约 \(release.megabytes) 并验证签名。", "About \(release.megabytes) will be downloaded and its signature checked."))
                 + (release.verified ? "" : L("\n\n这个版本未经测试，可能不兼容。", "\n\nThis build has not been tested and may not work.")))
        }
        .confirmationDialog(L("从本机的 Codex 复制运行时？", "Copy the runtime from the Codex on this Mac?"),
                            isPresented: $confirmingCopy) {
            Button(L("复制", "Copy")) { Task { await store.copyRuntime() } }
        } message: {
            Text(replaceWarning(L("来源：\(store.runtime?.copySource ?? "")。", "Source: \(store.runtime?.copySource ?? "").")))
        }
        .confirmationDialog(L("还原上一份运行时？", "Restore the previous runtime?"),
                            isPresented: $confirmingRestore) {
            Button(L("还原", "Restore")) { Task { await store.restoreRuntime() } }
        } message: {
            Text(L("与上一份对调，服务会重启。", "The two copies swap places and the service restarts."))
        }
    }

    private func replaceWarning(_ lead: String) -> String {
        lead + L("\n\n现有的一份留作备份，服务会重启。", "\n\nThe current copy is kept as a backup and the service restarts.")
    }

    // MARK: the copy in use

    @ViewBuilder private var current: some View {
        let runtime = store.runtime
        Panel(title: L("当前运行时", "Runtime in Use")) {
            Button(L("在访达中显示", "Show in Finder")) {
                NSWorkspace.shared.selectFile(runtime?.servicePath, inFileViewerRootedAtPath: "")
            }
            .buttonStyle(.quiet)
            .disabled(runtime?.servicePath == nil)
        } content: {
            if let runtime, runtime.installed {
                HStack(spacing: 13) {
                    Image(nsImage: NSWorkspace.shared.icon(forFile: runtime.servicePath ?? ""))
                        .resizable().frame(width: 38, height: 38)
                    VStack(alignment: .leading, spacing: 2) {
                        Text(store.serviceName).font(.system(size: 14, weight: .semibold))
                            .foregroundStyle(Theme.text)
                        Text(runtime.provenance.map { L("Codex \($0.version) · 服务 \(runtime.serviceVersion)",
                                                        "Codex \($0.version) · service \(runtime.serviceVersion)") }
                             ?? L("服务 \(runtime.serviceVersion)", "Service \(runtime.serviceVersion)"))
                            .font(.system(size: 11.5, design: .monospaced)).foregroundStyle(Theme.muted)
                    }
                    Spacer()
                    originTag(runtime.provenance)
                }
                .padding(.horizontal, 14)
                .padding(.vertical, 13)
                RowDivider()
                InfoRow(L("位置", "Location"), runtime.tree ?? runtime.servicePath ?? "—")
                RowDivider()
                InfoRow(L("来源", "Origin"), origin(runtime.provenance, tree: runtime.tree))
                if let kept = runtime.previous {
                    RowDivider()
                    InfoRow(L("上一份", "Previous"),
                            (kept.provenance.map { "Codex \($0.version) · " } ?? "") + kept.version)
                }
            } else if runtime != nil {
                Notice(symbol: "xmark.octagon", tint: Theme.red,
                       text: L("还没有运行时。检查可用版本后安装，或从本机的 Codex 复制。", "No runtime yet. Check for builds and install one, or copy it from the Codex app on this Mac."))
                    .padding(12)
            } else {
                EmptyRow(text: L("正在读取…", "Reading…"))
            }
            RowDivider()
            HStack(spacing: 8) {
                Button(L("检查可用版本", "Check Available Builds")) { Task { await store.checkFeed() } }
                    .disabled(store.feedLoading)
                if runtime?.copySource != nil {
                    Button(L("从本机 Codex 复制…", "Copy from Codex…")) { confirmingCopy = true }
                }
                if runtime?.previous != nil {
                    Button(L("还原上一份…", "Restore Previous…")) { confirmingRestore = true }
                }
                Spacer()
                if store.feedLoading { ProgressView().controlSize(.small) }
            }
            .buttonStyle(.pill)
            .disabled(busy)
            .padding(.horizontal, 14)
            .padding(.vertical, 11)
        }
    }

    private func originTag(_ provenance: Provenance?) -> some View {
        Group {
            if let provenance {
                provenance.verified
                    ? Tag(L("项目已验证", "Verified here"), tint: Theme.green)
                    : Tag(L("未经项目验证", "Not verified here"), tint: Theme.amber)
            } else {
                Tag(L("来源未记录", "Origin not recorded"), tint: Theme.faint)
            }
        }
    }

    private func origin(_ provenance: Provenance?, tree: String?) -> String {
        guard let provenance else {
            return tree == nil
                ? L("已安装的 Codex 桌面版里的组件", "Components inside the installed Codex app")
                : L("没有下载记录", "No download record")
        }
        let signature = provenance.signatureChecked
            ? L("Ed25519 签名已验", "Ed25519 signature checked") : L("未验归档签名", "archive signature not checked")
        return L("OpenAI 发布源 · \(provenance.fetchedAt) 下载 · \(signature)",
                 "OpenAI's feed · fetched \(provenance.fetchedAt) · \(signature)")
    }

    // MARK: what the feed offers

    @ViewBuilder private var releases: some View {
        if let error = store.feedError {
            Notice(symbol: "wifi.exclamationmark", tint: Theme.amber,
                   text: L("读不到发布源：", "The feed could not be read: ") + error)
        }
        if store.feedChecked {
            let verified = store.runtime?.verified ?? []
            let offered = Set(store.releases.map(\.version))
            if !verified.isEmpty && verified.allSatisfy({ !offered.contains($0) }) {
                Notice(symbol: "exclamationmark.triangle", tint: Theme.amber,
                       text: L("验证过的版本已经不在发布源里。下面的都没测过，不能用就点「还原上一份」。",
                               "The tested builds have left the feed. None below is tested; if one does not work, restore the previous runtime."))
            }
            Panel(title: L("可用版本", "Available Builds"),
                  note: L("签名验证通过才会替换现有的一份。", "The current copy is replaced only once every signature checks out.")) {
                if store.releases.isEmpty {
                    EmptyRow(text: L("发布源里没有适合这台 Mac 的构建", "The feed has no build for this Mac"))
                }
                ForEach(Array(store.releases.prefix(8).enumerated()), id: \.element.id) { index, release in
                    if index > 0 { RowDivider() }
                    HStack(spacing: 12) {
                        Text("Codex \(release.version)").font(.system(size: 12.5, design: .monospaced))
                            .foregroundStyle(Theme.text)
                        if index == 0 { Tag(L("最新", "Newest"), tint: Theme.accent) }
                        if release.verified { Tag(L("项目已验证", "Verified here"), tint: Theme.green) }
                        if release.version == store.runtime?.provenance?.version {
                            Tag(L("当前", "In use"), tint: Theme.text2)
                        }
                        Spacer()
                        Text([release.published?.formatted(date: .abbreviated, time: .omitted) ?? "",
                              release.megabytes].filter { !$0.isEmpty }.joined(separator: " · "))
                            .font(.system(size: 11.5)).foregroundStyle(Theme.muted)
                        Button(L("安装…", "Install…")) { installing = release }
                            .buttonStyle(.pill)
                            .disabled(busy)
                    }
                    .padding(.horizontal, 14)
                    .padding(.vertical, 9)
                }
            }
        }
    }
}

/// A replacement in progress, or how the last one ended.
struct JobPanel: View {
    @Environment(Store.self) private var store
    let job: RuntimeJob

    var body: some View {
        let tint: Color = job.running ? Theme.accent : job.failed ? Theme.red : Theme.green
        VStack(alignment: .leading, spacing: 11) {
            HStack(spacing: 9) {
                if job.running {
                    ProgressView().controlSize(.small)
                } else {
                    Circle().fill(tint).frame(width: 6, height: 6)
                }
                Text(job.running ? job.title
                     : job.failed ? job.title + L("：没有完成", ": did not finish")
                                  : job.title + L("：完成", ": done"))
                    .font(.system(size: 13, weight: .semibold)).foregroundStyle(Theme.text)
                Spacer()
                if let fraction = job.fraction {
                    Text("\(Int((fraction * 100).rounded()))%").font(Theme.mono).foregroundStyle(Theme.muted)
                }
                if !job.running {
                    Button(L("关闭", "Dismiss")) { store.job = nil }.buttonStyle(.quiet)
                }
            }
            if let fraction = job.fraction {
                GeometryReader { bar in
                    ZStack(alignment: .leading) {
                        Capsule().fill(Theme.track)
                        Capsule().fill(tint).frame(width: bar.size.width * min(max(fraction, 0), 1))
                    }
                }
                .frame(height: 4)
            }
            Text(job.lines.suffix(job.running ? 6 : 14).joined(separator: "\n"))
                .font(.system(size: 11.5, design: .monospaced))
                .foregroundStyle(Theme.text2)
                .textSelection(.enabled)
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.horizontal, 11)
                .padding(.vertical, 9)
                .background(Theme.inset, in: RoundedRectangle(cornerRadius: 8, style: .continuous))
            if !job.running && !job.failed {
                Text(L("下次调用起生效。", "In effect from the next call."))
                    .font(.system(size: 12)).foregroundStyle(Theme.muted)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .padding(14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .card(tint: tint)
    }
}
