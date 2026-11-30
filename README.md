# codex-computer-use

让 Claude Code、Cursor、Codex 这类 AI 客户端操作你的 Mac：读窗口内容和截图，点击、打字、滚动，读写浏览器标签页。
干活的是 OpenAI 的 Codex Computer Use 服务，本项目把它接成 MCP server、命令行和 Skill，另带一个管权限的 app。

- 不需要 Codex 桌面版在运行，也不需要 `codex` 命令行
- 默认什么都不放行：按应用、按网站授权，每次操作都记日志
- 只支持 Apple Silicon 的 macOS；不需要 Python

## 安装

**1. 装 CUA Console。** 引擎 `cua` 就在这个 app 里。在终端里运行：

```bash
curl -fsSL https://github.com/wangdefaa/codex-computer-use/releases/latest/download/install.sh | sh
```

装到「应用程序」；`~/Applications` 里已有一份就换那一份。终端下载的不带隔离标记，直接能打开。用浏览器从
[Releases](../../releases) 下载 zip 的，拖进「应用程序」后先执行 `xattr -dr com.apple.quarantine "/Applications/CUA Console.app"`。

也可以克隆本仓库自己构建（需要 Xcode 27 或它的命令行工具）：`tools/build-app.sh --install`，装到 `~/Applications`。

下面每一步在 app 的「说明」页里都有按本机路径写好的命令。

**2. 下载运行时。** OpenAI 的三个组件，约 620 MB，从 OpenAI 的发布源下载并验签（app 的「运行时」页也能做）：

```bash
CUA="$HOME/Applications/CUA Console.app/Contents/MacOS/cua"    # 装在 /Applications 的去掉 $HOME
"$CUA" --fetch-vendor     # 本机装了 Codex 的话，也可以用 --install-vendor 直接拷
"$CUA" --preflight        # 检查是否就绪
```

**3. 给系统权限。** 系统设置 → 隐私与安全性，给「ChatGPT Computer Use」（`com.openai.sky.CUAService`）打开辅助功能
和屏幕录制。

**4. 接入**，任选：

```bash
claude mcp add --scope user codex-computer-use -- "$CUA"                     # MCP（Claude Code）
ln -s "$PWD/skill/codex-computer-use" ~/.claude/skills/codex-computer-use    # Skill
"$CUA" --call get_app_state --json '{"app":"com.apple.TextEdit"}'            # 命令行
```

其他 MCP 客户端把 `cua` 的绝对路径填成 `command`。Skill 目录里的 `bin/cua` 只是个启动脚本，会去找装好的 app
（`CUA_BIN` 可以指到别的 `cua`）；app 包里 `Contents/Resources/skill/` 下也有一份同样的目录。
以前登记过 `cua.py` 的，先 `claude mcp remove codex-computer-use` 再登记。

**只会按网址登记的客户端**用 HTTP，默认关着：

```bash
"$CUA" --install-http     # 常驻监听 127.0.0.1:47318，令牌在 ~/.codex-computer-use/http-token；--remove-http 关掉
claude mcp add --transport http --scope user codex-computer-use http://127.0.0.1:47318/mcp \
    --header "Authorization: Bearer $(cat ~/.codex-computer-use/http-token)"
```

CUA Console 的「HTTP」页有同一个开关和这条命令。网址只写 `127.0.0.1`，不要写 `localhost`。

端口、监听地址、令牌都能改，那一页上也有。改端口或地址会换掉令牌，客户端要重新登记：

```bash
"$CUA" --install-http --port 48000 --bind 192.168.1.20    # 本机的一个 IPv4 地址；0.0.0.0 是全部
"$CUA" --set-http-token                                   # 自己定令牌：从标准输入读，16–256 个字符
"$CUA" --new-http-token                                   # 换一个随机的
```

不是 `127.0.0.1` 时别的设备也连得上，令牌在网络上不加密。它防不住什么，见 [SECURITY.md](SECURITY.md)。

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
| --------------------- | ---------------------------------------- |
| `allowlist`（默认） | 拒绝                                     |
| `ask`               | 弹窗问你：拒绝 / 允许 30 分钟 / 始终允许 |
| `open`              | 放行，不推荐                             |

`deny` 永远优先。浏览器按网站授权：`read` 能看，`write` 能点击和跳转，`deny` 不碰。

- `allow` / `deny` 写 bundle id 或应用名；`deny` 里写 `"browser"` 就是关掉浏览器工具。
- 网站写域名，包含它的子域名；`*` 表示全部。
- `screen_deny` 里的应用只给文字、不给截图；`screenshots_keep` 是命令行截图保留的张数（默认 50）。
- OpenAI 的服务自己还有一份禁止名单，本地放不开。
- AI 所在的应用（终端、Claude 这类）和 CUA Console 永远不让操作，写死在引擎里，名单放不开。

## CUA Console

改名单、看日志和截图、换运行时的 app，授权弹窗也由它显示。AI 操作不了它（引擎里写死拒绝），没法给自己放行。
设置里可以打开画中画（实验性，要给它屏幕录制权限）：AI 操作后台窗口时，用浮窗显示那个窗口的实时画面。

## 须知

- 这是真实的桌面控制，会点击、打字、提交表单。密码管理器这类应用请写进 `deny` 和 `screen_deny`。
- 网页、聊天里可能藏着写给 AI 的指令，本项目不做内容层面的防护。
- 依赖 OpenAI 的专有组件，它们改了协议就会失效。实测过的是 Codex 26.1120.50957（macOS 27.2，arm64）。
- 漏洞请按 [SECURITY.md](SECURITY.md) 私下报告。

## 文档

| 文档                                         | 内容                                                  |
| -------------------------------------------- | ----------------------------------------------------- |
| [SKILL.md](skill/codex-computer-use/SKILL.md) | 给 AI agent：工具清单、操作规范、排障表、用户常问的事 |
| [ARCHITECTURE.md](ARCHITECTURE.md)            | 原理                                                  |
| [AGENTS.md](AGENTS.md)                        | 给维护者；实测记录在 [FINDINGS.md](FINDINGS.md)        |

## 许可

[MIT](LICENSE)。不覆盖 OpenAI 的组件：它们受 OpenAI 自己的条款约束，本仓库和发布的 app 里都不带。
