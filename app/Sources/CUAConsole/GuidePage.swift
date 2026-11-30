import AppKit
import SwiftUI

/// How to get from a fresh install to an AI client that drives apps. The commands
/// name the engine inside this app; they are shown to be copied and are never run
/// from here, so nothing registers itself with a client behind the user's back.
struct GuideView: View {
    @Environment(Store.self) private var store

    private var binary: String { store.engine?.location.binary ?? "<…>/CUA Console.app/Contents/MacOS/cua" }
    private var skill: String {
        store.engine?.location.skillFolder ?? "<…>/CUA Console.app/Contents/Resources/skill/codex-computer-use"
    }
    private var cua: String { Engine.quoted(binary) }

    var body: some View {
        SettingsPage(.guide) {
            runtime
            permissions
            connect
            modes
            questions
        }
    }

    // MARK: 1 runtime

    private var runtime: some View {
        let installed = store.runtime?.installed ?? false
        return GuideStep(number: 1, title: L("准备运行时", "Get the Runtime")) {
            Text(L("OpenAI 的服务组件，要单独安装（约 200 MB）。", "OpenAI's service components, installed separately (about 200 MB)."))
            HStack(spacing: 12) {
                Button(installed ? L("查看或更新…", "View or Update…") : L("去安装…", "Install…")) {
                    store.page = .runtime
                }
                .buttonStyle(.pill)
                if store.runtime == nil {
                    Tag(L("正在读取…", "Reading…"), tint: Theme.faint)
                } else if installed {
                    Tag(L("已安装 \(store.runtime?.serviceVersion ?? "")", "Installed \(store.runtime?.serviceVersion ?? "")"),
                        tint: Theme.green)
                } else {
                    Tag(L("还没有安装", "Not installed"), tint: Theme.red)
                }
            }
        }
    }

    // MARK: 2 system permissions

    private var permissions: some View {
        GuideStep(number: 2, title: L("授予系统权限", "Grant the System Permissions")) {
            Text(L("把辅助功能和屏幕录制授予「\(store.serviceName)」，不是这个 app。", "Grant Accessibility and Screen Recording to \(store.serviceName), not to this app."))
            HStack(alignment: .firstTextBaseline, spacing: 10) {
                Tag(store.serviceAccess.word, tint: Theme.access(store.serviceAccess))
                Text(store.serviceAccess.note(logging: store.saved.auditEnabled))
                    .font(.system(size: 12)).foregroundStyle(Theme.muted)
                    .fixedSize(horizontal: false, vertical: true)
            }
            HStack {
                Button(L("辅助功能设置", "Accessibility Settings")) {
                    Grant.open(.accessibility, for: [Grant.service(store.runtime, name: store.serviceName)])
                }
                Button(L("屏幕录制设置", "Screen Recording Settings")) {
                    Grant.open(.screenRecording, for: [Grant.service(store.runtime, name: store.serviceName)])
                }
                Button(L("检查服务…", "Check the Service…")) { store.page = .status }
            }
            .buttonStyle(.pill)
        }
    }

    // MARK: 3 connect a client

    private var connect: some View {
        GuideStep(number: 3, title: L("接入 AI 客户端", "Connect an AI Client")) {
            if let error = store.cliError {
                Notice(symbol: "exclamationmark.triangle", tint: Theme.amber, text: error)
            }
            Text(L("任选一种，在终端里运行。", "Pick one and run it in Terminal."))
            GuideChoice(title: "MCP · Claude Code",
                        note: L("登记过旧的 cua.py 时，先运行 claude mcp remove codex-computer-use。", "If the old cua.py was registered, run claude mcp remove codex-computer-use first.")) {
                CommandBlock(text: "claude mcp add --scope user codex-computer-use -- \(cua)")
            }
            GuideChoice(title: L("MCP · 其他客户端", "MCP · Other Clients"),
                        note: L("写进客户端的 MCP 配置文件。", "Goes into the client's MCP configuration file.")) {
                CommandBlock(text: "{ \"mcpServers\": { \"codex-computer-use\": { \"command\": \(Self.json(binary)) } } }")
            }
            GuideChoice(title: "MCP · HTTP",
                        note: store.http?.installed == true
                            ? L("给按网址登记的客户端用，已开启。端口和令牌在", "For clients that register a server by URL. It is on; its port and token are on ")
                            : L("给按网址登记的客户端用。默认关着，先到", "For clients that register a server by URL. Off by default: turn it on on "),
                        link: L("「HTTP」页", "the HTTP page"),
                        after: store.http?.installed == true ? L("。", ".") : L("打开。", " first.")) {
                store.page = .http
            } content: {
                CommandBlock(text: HTTPStatus.command(for: store.http))
            }
            GuideChoice(title: "Skill · Claude Code / Codex",
                        note: L("Codex 把目标换成 ~/.codex/skills/codex-computer-use。", "For Codex the target is ~/.codex/skills/codex-computer-use.")) {
                CommandBlock(text: "ln -sfn \(Engine.quoted(skill)) ~/.claude/skills/codex-computer-use")
            }
            GuideChoice(title: L("命令行", "Command Line"),
                        note: L("没有参数也要写 --json '{}'。", "Pass --json '{}' even with no arguments.")) {
                CommandBlock(text: "\(cua) --call list_apps --json '{}'")
            }
            Text(L("路径指向本 app 内部，挪动 app 后要重新复制。", "The paths point inside this app; copy them again after moving it."))
                .font(.system(size: 12)).foregroundStyle(Theme.muted)
        }
    }

    // MARK: 4 modes

    private var modes: some View {
        GuideStep(number: 4, title: L("决定放行什么", "Decide What Is Allowed")) {
            VStack(alignment: .leading, spacing: 7) {
                ForEach(PolicyDraft.modes, id: \.self) { mode in
                    HStack(alignment: .firstTextBaseline, spacing: 10) {
                        Tag(ModeChoice.title(mode), tint: Theme.mode(mode))
                            .frame(width: 84, alignment: .leading)
                        Text(ModeChoice.note(mode)).foregroundStyle(Theme.muted)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
            }
            Text(L("「每次询问」时由本 app 弹窗，默认拒绝，超时也按拒绝处理。", "In Ask mode this app shows the dialog; the default is Deny, and so is no answer."))
            HStack {
                Button(L("应用…", "Apps…")) { store.page = .permissions }
                Button(L("网站…", "Sites…")) { store.page = .sites }
            }
            .buttonStyle(.pill)
        }
    }

    // MARK: 5 questions

    private var questions: some View {
        GuideStep(number: 5, title: L("常见问题", "Common Questions")) {
            GuideAnswer(L("状态页显示服务「未运行」", "The Status page says the service is not running"),
                        L("正常，下次调用时自动启动。", "That is normal; the next call starts it."))
            GuideAnswer("permissions are not granted (-10009)",
                        L("第 2 步的两项系统权限还没给「\(store.serviceName)」。",
                          "The two permissions of step 2 have not been given to \(store.serviceName)."))
            GuideAnswer("An approval dialog is waiting",
                        L("有授权弹窗在等你回答。", "An approval dialog is waiting for you."))
            GuideAnswer("never drives it",
                        L("AI 不能操作 CUA Console 本身，这一项放不开。", "An agent may never drive CUA Console itself."))
            GuideAnswer(L("操作 VS Code 这类应用时，读回来的内容没变", "Driving apps like VS Code, what is read back has not changed"),
                        L("这类应用在后台时读到的是旧画面，让 AI 先 focus_app。", "In the background such apps read back a stale picture; have the agent call focus_app first."))
            GuideAnswer(L("怎么卸载", "Uninstalling"),
                        L("先运行下面的命令，再删除本 app。数据都在 ~/.codex-computer-use。", "Run the command below, then delete this app. Everything it kept is in ~/.codex-computer-use."))
            CommandBlock(text: "\(cua) --remove-agent")
        }
    }

    private static func json(_ text: String) -> String {
        guard let data = try? JSONSerialization.data(withJSONObject: [text]),
              let encoded = String(data: data, encoding: .utf8) else { return "\"\(text)\"" }
        return String(encoded.dropFirst().dropLast()).replacingOccurrences(of: "\\/", with: "/")
    }
}

/// A numbered step of the guide.
struct GuideStep<Content: View>: View {
    let number: Int
    let title: String
    @ViewBuilder var content: () -> Content

    var body: some View {
        HStack(alignment: .top, spacing: 14) {
            Text("\(number)")
                .font(.system(size: 12, weight: .semibold, design: .rounded)).monospacedDigit()
                .foregroundStyle(Theme.accent)
                .frame(width: 24, height: 24)
                .background(Theme.accent.opacity(0.14), in: Circle())
            VStack(alignment: .leading, spacing: 11) {
                Text(title).font(.system(size: 15, weight: .semibold)).foregroundStyle(Theme.text)
                    .frame(minHeight: 24)
                content()
            }
            .font(Theme.body)
            .foregroundStyle(Theme.text2)
            .fixedSize(horizontal: false, vertical: true)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .padding(16)
        .card()
    }
}

/// One of several ways to do a step, with the command for it. The note under it may
/// carry a few words that lead to another page.
struct GuideChoice<Content: View>: View {
    let title: String
    let note: String
    var link = ""
    var after = ""
    var follow: () -> Void = {}
    @ViewBuilder var content: () -> Content

    init(title: String, note: String, @ViewBuilder content: @escaping () -> Content) {
        self.title = title
        self.note = note
        self.content = content
    }

    init(title: String, note: String, link: String, after: String, follow: @escaping () -> Void,
         @ViewBuilder content: @escaping () -> Content) {
        self.title = title
        self.note = note
        self.link = link
        self.after = after
        self.follow = follow
        self.content = content
    }

    /// One run of text, so that it wraps as one: the words that lead somewhere are
    /// a link in it, which `follow` answers.
    private var words: AttributedString {
        var words = AttributedString(note)
        guard !link.isEmpty else { return words }
        var leading = AttributedString(link)
        leading.link = URL(string: "cua-console:page")
        leading.foregroundColor = Theme.accent
        words.append(leading)
        words.append(AttributedString(after))
        return words
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(title).font(.system(size: 12, weight: .semibold)).foregroundStyle(Theme.text)
            content()
            Text(words).font(.system(size: 11.5)).foregroundStyle(Theme.muted)
                .fixedSize(horizontal: false, vertical: true)
                .environment(\.openURL, OpenURLAction { _ in
                    follow()
                    return .handled
                })
        }
        .padding(.top, 2)
    }
}

struct GuideAnswer: View {
    let question: String
    let answer: String

    init(_ question: String, _ answer: String) {
        self.question = question
        self.answer = answer
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(question).font(.system(size: 13, weight: .medium)).foregroundStyle(Theme.text)
                .textSelection(.enabled)
            Text(answer).font(.system(size: 12)).foregroundStyle(Theme.muted)
                .fixedSize(horizontal: false, vertical: true)
        }
    }
}
