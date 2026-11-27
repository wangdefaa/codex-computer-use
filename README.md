# codex-computer-use

把 **Codex Computer Use** 做成通用的 **MCP server / CLI / Skill**：任何 AI 客户端（Claude Code、Cursor、Codex…）
都能像人一样操作你的 Mac——读无障碍树和截图，点击、键入、滚动，也能读写浏览器标签页。

- **不依赖 Codex 桌面应用**：不需要它在运行，也不需要 `codex` CLI
- **只有一个文件**：`skill/codex-computer-use/bin/cua.py`，只用 Python 3 标准库
- **默认什么都不放行**：按 app、按网站授权，每次操作都有审计记录
- **仅支持 macOS arm64（Apple Silicon）**

工作原理见 [ARCHITECTURE.md](ARCHITECTURE.md)。

## 快速开始

### 1. 准备运行时

需要三个 OpenAI 组件（Computer Use 服务、`node_repl`、`node`）。装过 Codex 的机器会自动找到，没装过就取一份：

```bash
CUA=skill/codex-computer-use/bin/cua.py
"$CUA" --fetch-vendor      # 从 OpenAI 官方分发源下载并校验（约 620 MB）
"$CUA" --install-vendor    # 或者：从本机已装的 Codex 拷贝
"$CUA" --preflight         # 检查组件、socket、服务是否就绪
```

两种方式都装到 `~/.codex-computer-use/vendor/macos`，并校验 OpenAI 的签名与团队 ID。查找顺序、手动提取见
[vendor/README.md](vendor/README.md)。

### 2. 接入

在仓库根目录执行，三种方式任选：

```bash
# MCP（Claude Code；--scope user 对所有项目生效，不加只在当前目录生效）
claude mcp add --scope user codex-computer-use -- "$PWD/skill/codex-computer-use/bin/cua.py"

# Skill（Codex 把目标换成 ~/.codex/skills/codex-computer-use）
ln -s "$PWD/skill/codex-computer-use" ~/.claude/skills/codex-computer-use

# CLI（直接调用）
"$CUA" --call get_app_state --json '{"app":"com.apple.TextEdit"}'
```

其他 MCP 客户端在配置文件里加：

```json
{ "mcpServers": { "codex-computer-use": { "command": "/绝对路径/skill/codex-computer-use/bin/cua.py" } } }
```

CLI 输出 `{"tool","isError","content":[…]}`，出错退出码为 1。日志走 stderr，解析输出时别加 `2>&1`；没有参数也要写
`--json '{}'`。截图落盘到 `<state>/screenshots`，返回的是文件路径，只保留最近 50 张（策略里的 `screenshots_keep`，
`0` 表示不清理）。

**CLI 会留一个常驻进程**：服务在最后一个客户端断开后就退出，所以第一次 `--call` 会起一个常驻进程（同一个 `cua.py`）
替 CLI 留着连接——首次 1–2 秒，之后每次约 0.1 秒（MCP 是 0.01–0.3 秒）。它只管加速：策略每次重读，审批弹窗、审批锁、
审计都照常，只服务同一个用户、同一套环境变量，一次一个请求（忙的时候调用方自己跑），空闲 10 分钟自己退出。
`"$CUA" --stop-daemon` 立刻停掉它；`CUA_DAEMON_IDLE=0` 关闭这个机制，回到一次一进程：每次约 0.6 秒，紧挨着连续调用
约 1.6 秒（launchd 两次启动至少隔 1 秒）。

### 3. 授权

- **系统权限**：在 系统设置 → 隐私与安全性 中，给 `com.openai.sky.CUAService` 打开「辅助功能」和「屏幕录制」。
- **允许哪些 app 和网站**：写在 `~/.config/codex-computer-use/policy.json`，模板见
  [policy.example.json](skill/codex-computer-use/reference/policy.example.json)：

```json
{
  "mode": "allowlist",
  "allow": ["com.apple.TextEdit"],
  "deny": ["com.1password.1password"],
  "screen_deny": ["com.1password.1password"],
  "browser": { "read": ["developer.apple.com"], "write": ["github.com"], "deny": ["accounts.google.com"] }
}
```

## 工具

共 21 个。每个干什么、会不会改东西见 [TOOLS.md](TOOLS.md)（大白话）；agent 的操作规范见
[SKILL.md](skill/codex-computer-use/SKILL.md)。

| 分组       | 工具                                                                                                                                                           |
| ---------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 桌面应用   | `list_apps` `get_app_state` `click` `type_text` `paste` `press_key` `scroll` `drag` `set_value` `select_text` `perform_secondary_action` |
| 窗口与自检 | `focus_app` `frontmost_window` `computer_use_status`                                                                                                     |
| 浏览器     | `browser_status` `browser_tabs` `browser_tab_context` `browser_navigate` `browser_click` `browser_claim_tab` `browser_release`                   |

- 基本节奏：`get_app_state` 看一眼 → 动手 → 再 `get_app_state`。动作类工具加 `observe: true` 可以把动作后的状态
  一并带回，省掉第二次调用。
- 目标 app **不必在前台**：原生 app 在后台直接操作，前台不会被抢走。要先 `focus_app` 的是 Electron / 浏览器内核的 app
  （在后台时动作照常落地，读回来的树和截图却是旧的），以及要靠双击、拖拽来选中的操作。`get_app_state` 遇到没在运行的
  app 会把它启动并带到前台。
- `type_text` 自动选输入方式：纯 ASCII 走按键；含非 ASCII 字符，或输入法激活时含 ASCII 标点，改走剪贴板（逐行粘贴，
  换行仍是回车）。结果里的 `method` 写明实际方式，也可以用 `method: keys|paste` 指定。
- 浏览器工具靠 Codex / ChatGPT 的 Chrome 扩展，`browser_status` 里 `extensionHosts` 非空才能用。

## 权限与策略

判定顺序：服务端 `forbidden` / `denied`（本地放不开）→ 本地 `deny` → `allow` 或已记住的审批 → `mode`。

| `mode`              | 不在名单上的 app / 网站                              |
| --------------------- | ---------------------------------------------------- |
| `allowlist`（默认） | 拒绝，并告诉你怎么放行                               |
| `ask`               | 弹出系统对话框询问：拒绝 / 允许 30 分钟 / 始终允许；超时算拒绝 |
| `open`              | 放行（黑名单除外），不推荐                           |

浏览器**按网站**授权（服务端不管浏览器）：

| `browser` 里的列表 | 允许                                         |
| -------------------- | -------------------------------------------- |
| `read`             | 列出这些网站的标签页、读页面文字             |
| `write`            | 在这些网站上点击、跳转、占用标签页（包含读） |
| `deny`             | 一律不碰，优先级最高                         |

- `github.com` 连子域名一起覆盖，`*` 表示所有网站；贴整条网址也行，只认域名。
- 顶层 `deny` 里写 `"browser"` 就把浏览器工具整个关掉。
- 只读的 `list_apps`、`frontmost_window`、`browser_status` 和清理用的 `browser_release` 不校验。
- `screen_deny` 里的 app 不回传截图，只给无障碍文本。策略文件写坏了会**拒绝启动**，不会因此放宽。
- `ask` 的对话框默认按钮是「拒绝」，回车、Esc 和超时都算拒绝；弹窗期间所有 cua.py 进程都暂停执行动作，AI 没法自己点
  「允许」。策略里的 `approvals` 可调：`timeout`（秒，默认 120）、`prompt`（`dialog` 系统弹窗，或 `client` 改用
  MCP 客户端内的询问，客户端不支持时仍回落到弹窗）。
- 「允许 30 分钟」和「始终允许」都记在 `<state>/approvals.json`（前者带到期时间，时长是 `approvals.temporary_minutes`），
  CLI 调用和其他会话共用；`approvals.persist` 设为 `false` 时只留在当前进程的内存里。审计记在
  `<state>/audit.jsonl`：打字内容只记长度，网页只记域名，每次审批的结果也会记下；超过 1 MB 滚到 `audit.jsonl.1`
  （只留这一代）。

## 安全须知

- 这是**真实的桌面控制**：会移动鼠标、键入、提交表单，默认 `allowlist` 正是为此。
- 无障碍树可能带出屏幕上的隐私内容，密码管理器这类应用应同时写进 `deny` 和 `screen_deny`。
- 被操作的内容（网页、聊天）可能藏着针对 agent 的提示注入，本项目不做内容层防护；请遵循 SKILL.md 的安全确认清单。
- 审计日志是明文，状态目录默认对本机其他用户可读，多用户机器请收紧权限。漏洞请按 [SECURITY.md](SECURITY.md) 私下报告。

## 环境变量

| 变量                                                                                           | 作用                                                       | 默认                             |
| ---------------------------------------------------------------------------------------------- | ---------------------------------------------------------- | -------------------------------- |
| `CUA_MCP_STATE_DIR` / `CUA_MCP_POLICY`                                                     | 状态目录 / 指定策略文件                                    | `~/.config/codex-computer-use` |
| `CUA_VENDOR_DIR` / `CUA_VENDOR_DIRS`                                                       | 运行时目录（可用`:` 分隔多个）                           | 按查找顺序                       |
| `CUA_APPSERVER`                                                                              | `shim`（内置替身）/ `codex`（真实 CLI）                | `shim`                         |
| `CUA_SHIM_AUTH`                                                                              | `unauthenticated`（**不碰凭据**）/ `passthrough` | `unauthenticated`              |
| `CUA_SHIM_DEBUG` / `CUA_SHIM_TRACE`                                                        | shim 方法名日志 / 踪迹文件                                 | 关 / 开                          |
| `CUA_DAEMON_IDLE`                                                                            | CLI 常驻进程空闲多少秒后退出；`0` 表示不用常驻进程       | `600`                          |
| `CODEX_HOME`                                                                                 | Codex 家目录                                               | `~/.codex`                     |
| `CODEX_APP_PATH` `SKY_CUA_SERVICE_PATH` `CODEX_NODE_REPL` `CODEX_CLI` `CUA_SHIM_DIR` | 逐个组件手动指定                                           | 自动探测                         |

## 常见问题

| 现象                                                      | 处理                                                                                     |
| --------------------------------------------------------- | ---------------------------------------------------------------------------------------- |
| 所有工具都报连接错误                                      | 服务空闲会自己退出，守卫会自动拉起；重试，或先`--call computer_use_status --json '{}'` |
| 找不到运行时                                              | `"$CUA" --fetch-vendor`                                                                |
| `permissions are not granted (-10009)`                  | 给`com.openai.sky.CUAService` 打开辅助功能和屏幕录制                                   |
| `-10005 codex app-server exited`                        | `"$CUA" --preflight`；临时回退 `CUA_APPSERVER=codex`                                 |
| `frontmostApplicationChanged`                           | 先`focus_app` 再做                                                                     |
| Electron app 动作后状态没变、`verified: false`        | 它在后台时读到的是旧状态：先`focus_app`，隔一两秒再读，不要重发动作                    |
| Electron app 的树几乎是空的                             | 第一次读之后它才开始建树：稍等再`get_app_state` 一次                                   |
| `not allowed` / `deny list` / `-10006` / `-10015` | 策略拒绝，属预期；由你决定要不要放行                                                     |
| `bootstrapTimedOut`                                     | 你连的是官方`SkyComputerUseClient mcp`，改用本项目                                     |

完整排障表见 [SKILL.md](skill/codex-computer-use/SKILL.md) §8。

## 实测环境与局限

| 组件                      | 实测版本                                                   |
| ------------------------- | ---------------------------------------------------------- |
| macOS / Python            | 27.0（26A428）arm64 / 3.9.6（`/usr/bin/python3`）与 3.14 |
| Codex 桌面应用            | 26.924.22138（build 11645），bundle id`com.openai.codex` |
| `SkyComputerUseService` | 26.923.1001242                                             |
| 协议版本                  | `CodexComputerUseIPC-5`                                  |

- 依赖 OpenAI 专有组件：组件被卸载、改名或改协议就会失效；服务端升级协议会报 `-10013`，组件更新后请重跑 `tests/smoke.py`。
- shim 只实现了实测到的 5 个方法；服务新增调用会报 `method not found`，可用 `CUA_APPSERVER=codex` 回退。
- `get_app_state` 只能拿到 app 的 key window；更多边界见 [ARCHITECTURE.md](ARCHITECTURE.md) §9。

## 文档

| 文档                                         | 给谁看                             |
| -------------------------------------------- | ---------------------------------- |
| [TOOLS.md](TOOLS.md)                          | 想知道每个工具干什么的使用者       |
| [ARCHITECTURE.md](ARCHITECTURE.md)            | 想了解原理与调用流程的人           |
| [SKILL.md](skill/codex-computer-use/SKILL.md) | 使用本工具的 AI agent              |
| [AGENTS.md](AGENTS.md)                        | 改动本项目的维护者                 |
| [vendor/README.md](vendor/README.md)          | 运行时的来源、查找顺序、校验与许可 |

## 许可

本项目源码（`server.py`、`lib/`、`tools/`、`tests/`、`skill/`，含生成的 `cua.py`）以 [MIT](LICENSE) 发布。
MIT **不覆盖**所对接的 OpenAI 专有组件（`Codex Computer Use.app`、`node_repl`、`node`）：无论来自本机的 Codex、
`vendor/macos/` 还是 `--fetch-vendor`，都受 OpenAI 自己的条款约束，见 [vendor/README.md](vendor/README.md)。
