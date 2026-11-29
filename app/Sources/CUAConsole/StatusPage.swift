import AppKit
import CUAEngine
import SwiftUI

struct StatusView: View {
    @Environment(Store.self) private var store

    private func text(_ key: String) -> String {
        switch store.status[key] {
        case let value as String: return value
        case let value as [Any]: return value.map { "\($0)" }.joined(separator: ", ")
        case let value?: return "\(value)"
        case nil: return "—"
        }
    }

    private var serviceRunning: Bool { store.serviceRunning }

    private func word(_ key: String) -> String { store.status[key] as? String ?? "" }

    private var agentInstalled: Bool { !word("launchAgent").isEmpty && !word("launchAgent").hasPrefix("(") }
    private var agentLoaded: Bool { (store.status["launchAgentLoaded"] as? Bool) ?? false }
    private var runtimeInstalled: Bool { !word("vendorDir").isEmpty && !word("vendorDir").hasPrefix("(") }
    private var pluginInstalled: Bool { !word("browserPlugin").isEmpty && !word("browserPlugin").hasPrefix("(") }

    private var daemonRunning: Bool { word("cliDaemon").hasPrefix("running") }

    private var daemon: (state: String, tint: Color) {
        let report = word("cliDaemon")
        if report.hasPrefix("running (pid "), report.hasSuffix(")") {
            let pid = report.dropFirst("running (pid ".count).dropLast()
            return (L("运行中 · pid \(pid)", "Running · pid \(pid)"), Theme.green)
        }
        if report.hasPrefix("off") { return (L("已关闭（CUA_DAEMON_IDLE=0）", "Off (CUA_DAEMON_IDLE=0)"), Theme.faint) }
        return (L("未运行", "Not running"), Theme.faint)
    }

    /// The ChatGPT extension inside the user's browser, as this Mac sees it: a
    /// browser starts the local host when its extension connects, so a running
    /// host means a connected extension, and its parent process is the browser.
    private var browserExtension: (state: String, tint: Color) {
        guard ((store.status["browserHosts"] as? Int) ?? 0) > 0 else {
            return (L("未连接", "Not connected"), pluginInstalled ? Theme.amber : Theme.faint)
        }
        let names = (store.status["browserApps"] as? [String] ?? []).joined(separator: L("、", ", "))
        return (names.isEmpty ? L("已连接", "Connected") : L("已连接 · \(names)", "Connected · \(names)"),
                Theme.green)
    }

    /// The native host Codex installs on this Mac for that extension to talk to.
    private var browserComponent: (state: String, tint: Color) {
        guard pluginInstalled else { return (L("未安装", "Not installed"), Theme.faint) }
        let version = store.status["browserPluginVersion"] as? String ?? ""
        return (L("已安装 · \(version)", "Installed · \(version)"), Theme.green)
    }

    private var engineSource: String {
        switch store.engine?.location.source {
        case "bundled": return L("本 app 内置", "Inside this app")
        case "environment": return L("环境变量 CUA_CONSOLE_ENGINE 指定（开发用）", "Named by CUA_CONSOLE_ENGINE (development)")
        case "development": return L("开发构建（本 app 未打包）", "Development build (unbundled)")
        default: return "—"
        }
    }

    /// Wording and tint for the HTTP panel's State row across the four report shapes.
    static func httpState(_ report: HTTPStatus?) -> (state: String, tint: Color) {
        guard let report, report.installed else {
            return (L("未安装", "Not installed"), Theme.faint)
        }
        guard report.loaded else {
            return (L("已安装，未加载", "Installed, not loaded"), Theme.amber)
        }
        if let pid = report.pid {
            return (L("运行中 · pid \(pid)", "Running · pid \(pid)"), Theme.green)
        }
        return (L("已加载，未运行（端口被占用？见 http.log）",
                  "Loaded, not running (port in use? see http.log)"), Theme.amber)
    }

    var body: some View {
        SettingsPage(.status) {
            if let error = store.startupError {
                Notice(symbol: "exclamationmark.triangle", tint: Theme.amber, text: error)
            }
            Panel(title: L("引擎", "Engine")) {
                Button(L("在访达中显示", "Show in Finder")) {
                    NSWorkspace.shared.selectFile(store.engine?.location.binary, inFileViewerRootedAtPath: "")
                }
                .buttonStyle(.quiet)
                .disabled(store.engine == nil)
            } content: {
                SettingRow(L("来源", "Source")) {
                    Text(engineSource).font(.system(size: 12)).foregroundStyle(Theme.text2)
                }
                RowDivider()
                InfoRow(L("位置", "Location"), store.engine?.location.binary ?? "—")
                RowDivider()
                InfoRow(L("版本", "Version"), store.engineVersion.isEmpty ? "—" : store.engineVersion)
                RowDivider()
                InfoRow(L("数据目录", "Data folder"), store.statePath.isEmpty ? "—" : store.statePath)
            }
            Panel(title: L("Computer Use 服务", "Computer Use Service"),
                  note: L("有调用时启动，没人连接就退出。", "It starts on a call and exits once nothing is connected.")) {
                if store.statusLoading { ProgressView().controlSize(.small) }
                Button(L("刷新", "Refresh")) { Task { await store.reloadStatus() } }.buttonStyle(.quiet)
            } content: {
                StateRow(L("服务进程", "Service process"),
                         state: serviceRunning ? L("运行中 · pid \(text("servicePids"))", "Running · pid \(text("servicePids"))")
                                               : L("未运行", "Not running"),
                         tint: serviceRunning ? Theme.green : Theme.faint)
                RowDivider()
                StateRow(L("启动代理", "Launch agent"), detail: agentInstalled ? word("launchAgent") : "",
                         state: !agentInstalled ? L("未安装", "Not installed")
                              : agentLoaded ? L("已加载", "Loaded") : L("已安装，未加载", "Installed, not loaded"),
                         tint: !agentInstalled ? Theme.faint : agentLoaded ? Theme.green : Theme.amber)
                RowDivider()
                StateRow(L("命令行常驻进程", "CLI daemon"), state: daemon.state, tint: daemon.tint)
                RowDivider()
                StateRow(L("运行时", "Runtime"), detail: runtimeInstalled ? word("vendorDir") : "",
                         state: runtimeInstalled
                              ? L("已安装 · \(store.runtime?.serviceVersion ?? "")", "Installed · \(store.runtime?.serviceVersion ?? "")")
                              : L("未安装", "Not installed"),
                         tint: runtimeInstalled ? Theme.green : Theme.red)
                RowDivider()
                StateRow(L("授权弹窗", "Approval dialog"),
                         detail: store.drawsApprovals ? word("approvalDialog") : "",
                         state: store.approvalPending
                              ? L("正在等你回答，期间所有操作暂停", "Waiting for your answer; nothing runs meanwhile")
                              : store.drawsApprovals ? L("由本 app 显示", "Shown by this app")
                                                     : L("由系统对话框显示", "Shown by a system dialog"),
                         tint: store.approvalPending ? Theme.amber : store.drawsApprovals ? Theme.green : Theme.faint)
            }
            HTTPPanel()
            Panel(title: L("浏览器", "Browser"),
                  note: L("需要浏览器里的 ChatGPT 扩展（仅 Chromium 内核）和 Codex 的本机组件。", "Needs the ChatGPT extension in the browser (Chromium browsers only) and Codex's local component.")) {
                StateRow(L("浏览器扩展", "Browser extension"),
                         detail: "",
                         path: false, state: browserExtension.state, tint: browserExtension.tint)
                RowDivider()
                StateRow(L("本机组件", "Local component"),
                         detail: pluginInstalled ? word("browserPlugin")
                                                 : L("随 Codex 桌面版安装，本机还没有", "Comes with the Codex desktop app; not on this Mac"),
                         path: pluginInstalled, state: browserComponent.state, tint: browserComponent.tint)
            }
            Panel(title: L("操作", "Actions"),
                  note: L("两项系统权限要授予「\(store.serviceName)」。", "Both system permissions go to \(store.serviceName).")) {
                HStack(spacing: 8) {
                    Button(L("检查服务", "Check the Service")) { Task { await store.run(["--preflight"]) } }
                    Button(L("停止常驻进程", "Stop the CLI Daemon")) { Task { await store.run(["--stop-daemon"]) } }
                        .disabled(!daemonRunning)
                    Button(L("重装启动代理", "Reinstall the Launch Agent")) { Task { await store.run(["--install-agent"]) } }
                    Spacer()
                    if store.commandRunning { ProgressView().controlSize(.small) }
                }
                .buttonStyle(.pill)
                .disabled(store.engine == nil || store.commandRunning)
                .padding(.horizontal, 14)
                .padding(.vertical, 11)
                if let error = store.cliError {
                    Notice(symbol: "exclamationmark.triangle", tint: Theme.amber, text: error)
                        .padding(.horizontal, 14)
                        .padding(.bottom, 11)
                }
                RowDivider()
                HStack(spacing: 8) {
                    Button(L("辅助功能设置", "Accessibility Settings")) {
                        open("x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility")
                    }
                    Button(L("屏幕录制设置", "Screen Recording Settings")) {
                        open("x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture")
                    }
                    Button(L("打开数据目录", "Open the Data Folder")) {
                        NSWorkspace.shared.open(URL(fileURLWithPath: store.statePath))
                    }
                    .disabled(store.statePath.isEmpty)
                    Spacer()
                }
                .buttonStyle(.pill)
                .padding(.horizontal, 14)
                .padding(.vertical, 11)
                if !store.commandOutput.isEmpty {
                    Text(store.commandOutput.trimmingCharacters(in: .whitespacesAndNewlines))
                        .font(.system(size: 11.5, design: .monospaced))
                        .foregroundStyle(Theme.text2)
                        .textSelection(.enabled)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(.horizontal, 11)
                        .padding(.vertical, 9)
                        .background(Theme.inset, in: RoundedRectangle(cornerRadius: 8, style: .continuous))
                        .padding(.horizontal, 14)
                        .padding(.bottom, 12)
                }
            }
        }
        .task {
            while !Task.isCancelled {
                await store.reloadStatus()
                try? await Task.sleep(for: .seconds(5))
            }
        }
    }

    private func open(_ address: String) {
        if let url = URL(string: address) { NSWorkspace.shared.open(url) }
    }
}

/// MCP over HTTP: the switch, where the listener is, and its token.
///
/// Nothing is done here: turning it on or off, moving it and replacing the token
/// are each one command of the bundled `cua` (`Store`), and what the rows show is
/// what the engine reports.
struct HTTPPanel: View {
    @Environment(Store.self) private var store

    /// Where a listener is: an address and a port.
    struct Place: Equatable {
        var bind = HTTP.defaultBind
        var port = HTTP.defaultPort
    }

    /// What the two fields hold: the listener's own place until the person types.
    @State private var typed = Place()
    /// The place the fields were last filled with from the report.
    @State private var reported: Place?
    @State private var askingToken = false
    @State private var confirmingNew = false

    private var installed: Bool { store.http?.installed ?? false }
    private var busy: Bool { store.engine == nil || store.commandRunning }
    private var place: Place? { store.http.map { Place(bind: $0.bind, port: $0.port) } }
    private var moved: Bool { typed != (reported ?? Place()) }
    private var bindProblem: String? { HTTPStatus.bindProblem(typed.bind) }

    private var power: Binding<Bool> {
        Binding(
            get: { installed },
            set: { wanted in
                guard wanted != installed else { return }
                if wanted {
                    guard bindProblem == nil else { return }
                    store.toggleHTTP(true, port: typed.port, bind: typed.bind)
                } else {
                    store.toggleHTTP(false)
                }
            }
        )
    }

    /// What the line under "Listens on" says: what is wrong with the address, or who can reach it.
    static func reach(_ bind: String) -> (text: String, tint: Color) {
        if let problem = HTTPStatus.bindProblem(bind) { return (problem, Theme.red) }
        if HTTP.isLoopback(bind) { return (L("只有这台 Mac 连得上。", "Only this Mac can connect."), Theme.muted) }
        return (L("别的设备也连得上，令牌在网络上不加密。",
                  "Other devices can connect, and the token crosses the network unencrypted."), Theme.amber)
    }

    private var address: String {
        guard let url = store.http?.url, !url.isEmpty else { return "—" }
        return url
    }

    private var tokenFile: String {
        guard let report = store.http, report.tokenPresent, !report.tokenFile.isEmpty else { return "—" }
        return report.tokenFile
    }

    var body: some View {
        let state = StatusView.httpState(store.http)
        let reach = Self.reach(typed.bind)
        Panel(title: L("HTTP 接入", "HTTP Access"),
              note: L("给按网址登记的客户端用，默认关闭。",
                      "For clients that register a server by URL. Off by default.")) {
            SettingRow(
                L("常驻监听", "Resident listener"),
                installed
                    ? L("关闭会删除令牌，客户端要重新登记。",
                        "Turning it off deletes the token; clients must be registered again.")
                    : ""
            ) {
                Segmented(power, [(false, L("关闭", "Off")), (true, L("开启", "On"))])
                    .disabled(busy || (!installed && bindProblem != nil))
            }
            RowDivider()
            StateRow(L("状态", "State"), state: state.state, tint: state.tint)
            RowDivider()
            HStack(spacing: 12) {
                VStack(alignment: .leading, spacing: 2) {
                    Text(L("监听地址和端口", "Address and port")).font(Theme.body).foregroundStyle(Theme.text)
                    Text(reach.text).font(.system(size: 11.5)).foregroundStyle(reach.tint)
                        .fixedSize(horizontal: false, vertical: true)
                }
                Spacer(minLength: 12)
                if installed && moved {
                    Button(L("应用", "Apply")) { store.toggleHTTP(true, port: typed.port, bind: typed.bind) }
                        .buttonStyle(.pill)
                        .disabled(busy || bindProblem != nil)
                        .help(L("在新的地址和端口上重新启动，令牌会换成新的", "Start again at the new place, with a new token"))
                        .transition(.opacity)
                }
                HStack(spacing: 5) {
                    TextField(HTTP.defaultBind, text: $typed.bind)
                        .multilineTextAlignment(.trailing)
                        .field()
                        .font(Theme.mono)
                        .frame(width: 124)
                    Text(":").font(Theme.mono).foregroundStyle(Theme.muted)
                    NumberField(value: $typed.port, range: HTTP.portRange, unit: "")
                }
                .disabled(busy)
            }
            .padding(.horizontal, 14)
            .padding(.vertical, 10)
            .frame(minHeight: 44)
            .animation(Motion.state, value: installed && moved)
            RowDivider()
            InfoRow(L("地址", "Address"), address)
            RowDivider()
            HStack(spacing: 12) {
                VStack(alignment: .leading, spacing: 2) {
                    Text(L("令牌文件", "Token file")).font(Theme.body).foregroundStyle(Theme.text)
                    Text(tokenFile).font(.system(size: 11, design: .monospaced)).foregroundStyle(Theme.muted)
                        .lineLimit(2).truncationMode(.middle).textSelection(.enabled)
                }
                Spacer(minLength: 12)
                Button(L("自定义…", "Use Your Own…")) { askingToken = true }
                Button(L("重新生成…", "New Random One…")) { confirmingNew = true }
            }
            .buttonStyle(.pill)
            .disabled(busy)
            .padding(.horizontal, 14)
            .padding(.vertical, 10)
            .frame(minHeight: 44)
            if !store.httpNote.isEmpty {
                RowDivider()
                HStack(alignment: .firstTextBaseline, spacing: 8) {
                    Image(systemName: store.httpFailed ? "xmark.octagon" : "checkmark.circle")
                        .font(.system(size: 11, weight: .semibold))
                        .foregroundStyle(store.httpFailed ? Theme.red : Theme.green)
                    Text(store.httpNote).font(.system(size: 12)).foregroundStyle(Theme.text2)
                        .textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
                    Spacer(minLength: 0)
                }
                .padding(.horizontal, 14)
                .padding(.vertical, 10)
                .transition(.opacity)
            }
        }
        .animation(Motion.state, value: store.httpNote)
        .onChange(of: place, initial: true) { _, now in
            // The report changed. The fields follow it unless the person has typed
            // something else into them and not yet applied it.
            guard let now else { return }
            if reported == nil || !moved { typed = now }
            reported = now
        }
        .sheet(isPresented: $askingToken) {
            TokenSheet { token in Task { await store.replaceHTTPToken(token) } }
        }
        .confirmationDialog(L("换一个新的随机令牌？", "Replace the token with a new random one?"),
                            isPresented: $confirmingNew) {
            Button(L("重新生成", "Replace"), role: .destructive) { Task { await store.replaceHTTPToken(nil) } }
        } message: {
            Text(L("现在的令牌立即失效，客户端要用新令牌重新登记。",
                   "The token in use stops working at once; clients must be registered again with the new one."))
        }
    }
}

/// A token of the user's own, typed here and handed to the engine on its stdin. It
/// is held only while this sheet is open.
struct TokenSheet: View {
    @Environment(\.dismiss) private var dismiss
    let use: (String) -> Void
    @State private var token = ""
    @State private var shown = false

    /// What was typed, less the blanks and the newline a paste brings along.
    private var entered: String { token.trimmingCharacters(in: .whitespacesAndNewlines) }

    var body: some View {
        let problem = HTTPStatus.tokenProblem(entered)
        VStack(alignment: .leading, spacing: 12) {
            Text(L("自定义令牌", "Your Own Token")).font(.system(size: 15, weight: .semibold))
                .foregroundStyle(Theme.text)
            Text(L("\(HTTP.tokenLengths.lowerBound) 到 \(HTTP.tokenLengths.upperBound) 个字符：字母、数字和 - . _ ~ + /。越长越随机越好。现在的令牌立即失效。",
                   "\(HTTP.tokenLengths.lowerBound) to \(HTTP.tokenLengths.upperBound) characters: letters, digits and - . _ ~ + /. Long and random is best. The token in use stops working at once."))
                .font(.system(size: 12)).foregroundStyle(Theme.muted)
                .fixedSize(horizontal: false, vertical: true)
            HStack(spacing: 8) {
                Group {
                    if shown {
                        TextField(L("令牌", "Token"), text: $token)
                    } else {
                        SecureField(L("令牌", "Token"), text: $token)
                    }
                }
                .field()
                .font(Theme.mono)
                Button(shown ? L("隐藏", "Hide") : L("显示", "Show")) { shown.toggle() }.buttonStyle(.pill)
            }
            Text(entered.isEmpty ? " " : (problem ?? L("可以用。", "This one will do.")))
                .font(.system(size: 11.5))
                .foregroundStyle(problem == nil ? Theme.green : Theme.amber)
            HStack {
                Spacer()
                Button(L("取消", "Cancel")) { dismiss() }
                    .buttonStyle(.pillLarge).keyboardShortcut(.cancelAction)
                Button(L("使用", "Use It")) {
                    use(entered)
                    dismiss()
                }
                .buttonStyle(PillButtonStyle(prominent: true, large: true))
                .keyboardShortcut(.defaultAction)
                .disabled(problem != nil)
            }
        }
        .padding(20)
        .frame(width: 460)
        .background(Theme.sheet)
    }
}
