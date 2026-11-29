# codex-computer-use

让 Claude Code、Cursor、Codex 这类 AI 客户端操作你的 Mac：读窗口内容和截图，点击、打字、滚动，读写浏览器标签页。
干活的是 OpenAI 的 Codex Computer Use 服务，本项目把它接成 MCP server、命令行和 Skill，另带一个管权限的 app。

- 不需要 Codex 桌面版在运行，也不需要 `codex` 命令行
- 默认什么都不放行：按应用、按网站授权，每次操作都记日志
- 只支持 Apple Silicon 的 macOS；需要 Python 3，只用标准库

## 安装

**1. 拿到它。** 克隆本仓库；或者从 [Releases](../../releases) 下载 `CUA Console.app`，它带着同一份技能目录，打开后照
「说明」页走。下载的 app 没有公证，第一次打开前先执行
`xattr -dr com.apple.quarantine "/Applications/CUA Console.app"`。两样都有时，MCP、Skill、命令行只指向其中一份。

**2. 下载运行时。** OpenAI 的三个组件，约 620 MB，从 OpenAI 的发布源下载并验签：

```bash
CUA="$PWD/skill/codex-computer-use/bin/cua.py"
"$CUA" --fetch-vendor     # 本机装了 Codex 的话，也可以用 --install-vendor 直接拷
"$CUA" --preflight        # 检查是否就绪
```

**3. 给系统权限。** 系统设置 → 隐私与安全性，给「ChatGPT Computer Use」（`com.openai.sky.CUAService`）打开辅助功能
和屏幕录制。

**4. 接入**，三选一：

```bash
claude mcp add --scope user codex-computer-use -- "$CUA"                     # MCP（Claude Code）
ln -s "$PWD/skill/codex-computer-use" ~/.claude/skills/codex-computer-use    # Skill
"$CUA" --call get_app_state --json '{"app":"com.apple.TextEdit"}'            # 命令行
```

其他 MCP 客户端把 `cua.py` 的绝对路径填成 `command`。

## 授权

允许哪些应用和网站，写在 `~/.codex-computer-use/policy.json`
（[模板](skill/codex-computer-use/reference/policy.example.json)），或者在 CUA Console 里勾选：

```json
{
  "mode": "allowlist",
  "allow": ["com.apple.TextEdit"],
  "deny": ["com.1password.1password"],
  "browser": { "read": ["developer.apple.com"], "write": ["github.com"], "deny": ["accounts.google.com"] }
}
```

| `mode`              | 名单以外的应用和网站                     |
| ------------------- | ---------------------------------------- |
| `allowlist`（默认） | 拒绝                                     |
| `ask`               | 弹窗问你：拒绝 / 允许 30 分钟 / 始终允许 |
| `open`              | 放行，不推荐                             |

`deny` 永远优先。浏览器按网站授权：`read` 能看，`write` 能点击和跳转，`deny` 不碰。

- `allow` / `deny` 写 bundle id 或应用名；`deny` 里写 `"browser"` 就是关掉浏览器工具。
- 网站写域名，包含它的子域名；`*` 表示全部。
- `screen_deny` 里的应用只给文字、不给截图；`screenshots_keep` 是命令行截图保留的张数（默认 50）。
- OpenAI 的服务自己还有一份禁止名单，本地放不开。

## CUA Console

改名单、看日志和截图、换运行时的 app，授权弹窗也由它显示。AI 操作不了它（引擎里写死拒绝），没法给自己放行。
设置里可以打开画中画（实验性，要给它屏幕录制权限）：AI 操作后台窗口时，用浮窗显示那个窗口的实时画面。

```bash
tools/build-app.sh --install     # 构建并装到 ~/Applications，需要 Xcode 或命令行工具
```

## 须知

- 这是真实的桌面控制，会点击、打字、提交表单。密码管理器这类应用请写进 `deny` 和 `screen_deny`。
- 网页、聊天里可能藏着写给 AI 的指令，本项目不做内容层面的防护。
- 依赖 OpenAI 的专有组件，它们改了协议就会失效。实测过的是 Codex 26.1120.50957（macOS 27.2，arm64）。
- 漏洞请按 [SECURITY.md](SECURITY.md) 私下报告。

## 文档

| 文档                                          | 内容                                                  |
| --------------------------------------------- | ----------------------------------------------------- |
| [SKILL.md](skill/codex-computer-use/SKILL.md) | 给 AI agent：工具清单、操作规范、排障表、用户常问的事 |
| [ARCHITECTURE.md](ARCHITECTURE.md)            | 原理                                                  |
| [AGENTS.md](AGENTS.md)                        | 给维护者；实测记录在 [FINDINGS.md](FINDINGS.md)       |

## 许可

[MIT](LICENSE)。不覆盖 OpenAI 的组件：它们受 OpenAI 自己的条款约束，本仓库和发布的 app 里都不带。
