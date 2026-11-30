import AppKit
import CUAEngine
import SwiftUI

/// MCP over HTTP, on a page of its own: the listener, then the command that
/// registers it with a client. The command is shown to be copied and is never run
/// from here.
struct HTTPView: View {
    @Environment(Store.self) private var store

    private var url: String {
        guard let url = store.http?.url, !url.isEmpty else { return HTTPStatus.defaultURL }
        return url
    }

    private var tokenFile: String {
        guard let file = store.http?.tokenFile, !file.isEmpty else { return HTTPStatus.defaultTokenFile }
        return file
    }

    var body: some View {
        SettingsPage(.http) {
            if let error = store.cliError {
                Notice(symbol: "exclamationmark.triangle", tint: Theme.amber, text: error)
            }
            HTTPPanel()
            Panel(title: L("登记到客户端", "Register a Client"),
                  note: L("开启后在终端里运行。令牌会写进客户端的配置。",
                          "Run it in Terminal once the listener is on. The token is written into the client's configuration.")) {
                CommandBlock(text: HTTPStatus.command(url: url, tokenFile: tokenFile))
                    .padding(12)
            }
        }
        .task {
            while !Task.isCancelled {
                await store.reloadHTTP()
                try? await Task.sleep(for: .seconds(5))
            }
        }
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

    /// Wording and tint for the HTTP panel's State row across the four report shapes.
    static func state(_ report: HTTPStatus?) -> (state: String, tint: Color) {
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

    /// The listener's log is kept beside its token, which is where the listener was
    /// installed from and need not be this app's own data folder.
    static func log(beside tokenFile: String, else folder: String) -> String {
        let beside = tokenFile.isEmpty ? folder : (tokenFile as NSString).deletingLastPathComponent
        return beside.isEmpty ? "—" : (beside as NSString).appendingPathComponent("http.log")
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
        let state = Self.state(store.http)
        let reach = Self.reach(typed.bind)
        Panel(title: L("监听", "Listener"),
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
            RowDivider()
            InfoRow(L("日志", "Log"), Self.log(beside: store.http?.tokenFile ?? "", else: store.statePath))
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
