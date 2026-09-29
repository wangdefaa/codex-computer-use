# codex-computer-use

把 **Codex Computer Use** 变成通用 **MCP server / CLI / Skill**：任何 MCP 宿主（Claude Code、Cursor、
Codex…）都能驱动 macOS 桌面应用，**不需要 Codex 主程序运行，也不需要 `codex` CLI**。

> **平台要求**：仅适配 **macOS arm64（Apple Silicon）**。

## 原理

官方的 `SkyComputerUseClient mcp` 能应答 `initialize` / `tools/list`，但任何工具调用都返回
`bootstrapTimedOut`：它被动等待 Codex 主程序经 Apple Event 下发 mach port，外部 spawn 拿不到。真正的数据面
是一个 Unix socket，且用 `LOCAL_PEERTOKEN` 校验对端代码签名，裸进程会被直接断开。

本项目借用 Codex 自带、已签名且带 app-group 授权的 `node_repl` 作为受信跳板，再用一个小 shim 顶替
`codex app-server`：

```
MCP 宿主 / shell
   │ stdio MCP 或 CLI
   ▼
cua.py            工具、参数校验、授权层、服务守卫
   │ 驱动 node_repl 的 js 工具
   ▼
node_repl         OpenAI 签名 + app-group 授权，唯一能合法连 socket 的现成载体
   │ 4 字节小端长度前缀 + JSON-RPC
   ▼
computeruse.sock → SkyComputerUseService → AppKit / Accessibility → 你的 Mac
                     └── app-server shim（取代 codex CLI）
```

协议细节与实测事实见 [AGENTS.md](AGENTS.md)。

## 快速开始

唯一的运行形态是自包含单文件 `skill/codex-computer-use/bin/cua.py`（仅用 Python 3 标准库，拷到哪儿都能跑）。

```bash
CUA=skill/codex-computer-use/bin/cua.py
"$CUA" --preflight        # 组件 / socket / 服务 / 运行时
"$CUA" --status           # 实时桥接状态
"$CUA" --fetch-vendor     # 还没有运行时时（见下节）
```

**MCP 接入**：

```bash
claude mcp add codex-computer-use -- "$PWD/skill/codex-computer-use/bin/cua.py"
```

```json
{ "mcpServers": { "codex-computer-use": {
    "command": "/绝对路径/skill/codex-computer-use/bin/cua.py", "args": [] } } }
```

**CLI**（没有 MCP 宿主时）：

```bash
"$CUA" --list-tools
"$CUA" --call get_app_state --json '{"app":"com.apple.TextEdit"}'
"$CUA" --call click --json '{"app":"com.apple.TextEdit","element_index":"7"}'
```

输出 `{"tool","isError","content":[…]}`，出错退出码 1；图像块落盘并替换为 `{"type":"image","path":"…"}`；
日志走 stderr，管道给 `jq` 时不要用 `2>&1`。

**装成 Skill**：

```bash
ln -s "$PWD/skill/codex-computer-use" ~/.claude/skills/codex-computer-use   # Codex 用 ~/.codex/skills/
```

`cua.py` 由 `python3 tools/build-single-file.py` 从 `server.py` + `lib/` 生成；源码以可读原始字符串内嵌，
`--unpack DIR` 可逐字节还原供审阅。

## 运行时从哪来

需要三个 OpenAI 组件：`Codex Computer Use.app`（引擎）、`node_repl`（受信对端）、`node`（JS 运行时）。
拷贝后签名、授权与 TCC 权限都保持有效。任选一种获取方式：

```bash
# 1) 从官方分发源下载（无需先装 Codex）
"$CUA" --vendor-list             # 可下载的版本
"$CUA" --fetch-vendor            # 项目验证过的版本；加 latest 取最新发布版

# 2) 从本机已装的 Codex 拷贝
"$CUA" --install-vendor

# 3) 手动提取（.app 是密封签名包，必须用 ditto 整体拷贝，不能 cp -R）
DEST="$HOME/.codex-computer-use/vendor/macos"; mkdir -p "$DEST/bin"
ditto ~/.codex/computer-use/"Codex Computer Use.app" "$DEST/Codex Computer Use.app"
cp /Applications/ChatGPT.app/Contents/Resources/cua_node/bin/{node_repl,node} "$DEST/bin/"
```

前两种都落到 `~/.codex-computer-use/vendor/macos`。下载路径默认有两道校验：用 app 内嵌的 Sparkle 公钥对
**归档字节**做 Ed25519 验签（对任意版本都成立，不依赖哈希白名单），再对各组件 `codesign --verify --strict`
并要求 TeamIdentifier 为 `2DC432GLL2`（`--install-vendor` 拷贝后做同样的 codesign 与 Team ID 校验）；结果写入
`<dest>/provenance.json`。feed 目前只发布 arm64；官网下载页的
`ChatGPT.dmg` 是 ChatGPT 应用，不含这些组件。

**查找顺序**：`CUA_VENDOR_DIRS`/`CUA_VENDOR_DIR` → `~/.codex-computer-use` → `<仓库>/vendor/macos` → 本机已装的
Codex。`--vendor` 标出命中项；缺运行时时 `--status`、`--preflight` 和报错信息都会给出 `--fetch-vendor` 命令。

## 工具

`list_apps`、`get_app_state`、`click`、`type_text`、`paste`、`press_key`、`scroll`、`drag`、`set_value`、
`select_text`、`perform_secondary_action`，外加本项目的 `computer_use_status`（桥接与服务健康度）。

- 每个 turn 首次操作前先调 `get_app_state`：返回无障碍树 + 截图，默认树为增量，`disable_diff: true` 取全量。
- 动作类工具遇到未开会话时会自动建会话并重试一次。
- `paste` 走剪贴板插入文本（长文本比 `type_text` 快且稳），`format` 取 `text` / `md` / `html`：`text` 原样、
  `md` 按 Markdown 渲染、`html` 按富文本渲染；服务在粘贴期间换用剪贴板并在结束后还原。需要目标应用有聚焦的
  可编辑元素且响应 ⌘V。

参数与操作流程见 [SKILL.md](skill/codex-computer-use/SKILL.md)。

## 授权与策略

通用宿主没有 Codex 的审批通道，本项目在服务端策略之后自建本地层，按顺序判定：

1. 服务端 `forbidden` / `denied` → 永远拒绝，本地无法放宽
2. 本地 `deny` → 拒绝
3. 本地 `allow` 或已记住的审批 → 放行
4. `mode`：`open` 放行；`ask` 能询问时弹窗（可记住）；`allowlist`（默认）拒绝并给出放行方法

策略文件 `~/.config/codex-computer-use/policy.json`（模板见 `skill/codex-computer-use/reference/policy.example.json`）：

```json
{ "mode": "allowlist", "allow": ["com.apple.TextEdit"],
  "deny": ["com.1password.1password"], "screen_deny": ["com.1password.1password"] }
```

`screen_deny` 的应用不回传截图（无障碍文本仍可用）；策略文件损坏时**拒绝启动**而非放宽。审批记录在
`<state>/approvals.json`，审计日志在 `<state>/audit.jsonl`（输入类工具的正文只记长度）。

## 安全须知

- 这是**真实的桌面控制**：会移动鼠标、键入、提交表单，默认 `allowlist` 正是为此。
- 无障碍树可能含屏幕上的隐私内容，密码管理器等应同时进 `deny` 与 `screen_deny`。
- 被操作应用的内容（网页、聊天）可能含针对 agent 的提示注入；本项目不做内容层防护，需在宿主侧设策略并遵循
  SKILL.md 的安全确认清单。
- 审计日志是明文，且状态目录默认对本机其他用户可读；多用户机器上请收紧权限（见 [SECURITY.md](SECURITY.md)）。

发现漏洞请按 [SECURITY.md](SECURITY.md) 私下报告，不要公开提 issue。

## 环境变量

| 变量                                                                                               | 作用                                                       | 默认                             |
| -------------------------------------------------------------------------------------------------- | ---------------------------------------------------------- | -------------------------------- |
| `CODEX_HOME`                                                                                     | Codex 家目录                                               | `~/.codex`                     |
| `CUA_VENDOR_DIR` / `CUA_VENDOR_DIRS`                                                           | 运行时目录（可`:` 分隔多个）                             | 按查找顺序                       |
| `CUA_APPSERVER`                                                                                  | `shim`（内置替身）/ `codex`（真实 CLI）                | `shim`                         |
| `CUA_SHIM_AUTH`                                                                                  | `unauthenticated`（**不碰凭据**）/ `passthrough` | `unauthenticated`              |
| `CUA_SHIM_DEBUG` / `CUA_SHIM_TRACE`                                                            | shim 方法名日志 / 踪迹文件                                 | 关 / 开                          |
| `CUA_MCP_STATE_DIR` / `CUA_MCP_POLICY`                                                         | 状态目录 / 显式策略文件                                    | `~/.config/codex-computer-use` |
| `CODEX_APP_PATH`、`SKY_CUA_SERVICE_PATH`、`CODEX_NODE_REPL`、`CODEX_CLI`、`CUA_SHIM_DIR` | 逐个组件的手动覆盖                                         | 自动探测                         |

## 常见问题

| 现象                                                           | 处理                                                                             |
| -------------------------------------------------------------- | -------------------------------------------------------------------------------- |
| 所有工具报连接错误 / socket`ENOENT`                          | 服务未起或空闲回收，守卫会自动拉起；重试或`--call computer_use_status`         |
| 没有可用运行时                                                 | `"$CUA" --fetch-vendor`                                                        |
| `bootstrapTimedOut`                                          | 你在用官方`SkyComputerUseClient mcp`，改用本 server                            |
| `-10005 codex app-server exited` / shim `method not found` | `--preflight`、`CUA_SHIM_DEBUG=1`；临时回退 `CUA_APPSERVER=codex`          |
| `permissions are not granted (-10009)`                       | 系统设置 → 隐私与安全性，给`com.openai.sky.CUAService` 授予辅助功能与屏幕录制 |
| `noActiveSession` / `frontmostApplicationChanged`          | 先`get_app_state`；目标应用需在前台                                            |
| `-10006 appNotAllowed` / `-10015 blockedURL`               | 服务端策略拒绝，属预期，无法本地绕过                                             |

完整排障表见 SKILL.md §8，维护者排障手册见 AGENTS.md §5。

## 实测基线与局限

| 组件                          | 实测版本                                                                |
| ----------------------------- | ----------------------------------------------------------------------- |
| macOS / Python                | 27.0（26A428）arm64 / 3.9.6（`/usr/bin/python3`，**仅标准库**） |
| Codex 桌面应用                | 26.924.22138（build 11645），bundle id`com.openai.codex`              |
| `SkyComputerUseService`     | 26.923.1001242（`LSMinimumSystemVersion` 14.4）                       |
| `codex` CLI / `node_repl` | 0.158.0-alpha.2.1 / 随 Codex 分发（MCP`serverInfo` = `rmcp 1.5.0`） |
| 计算机控制协议                | `CodexComputerUseIPC-5`                                               |

覆盖范围均为该环境实测：工具面（`list_apps`、`get_app_state`、一次真实 `press_key`）、单文件与源码两种运行
形态、`shim` 与 `codex` 两条后端，全程 Codex 主程序未运行。组件版本变化后请重跑 `tests/smoke.py`。

局限：

- 依赖专有组件，组件被卸载、改名或改协议即失效；协议版本固定为 `CodexComputerUseIPC-5`，服务端升级会报 `-10013`。
- shim 只实现了实测观测到的 5 个方法，服务端新增调用会 `method not found`（用 `CUA_APPSERVER=codex` 回退）。
- 仅 macOS arm64（Apple Silicon）；未纳入音频录制、Chrome 扩展、窗口级 API。

## 许可

本项目源码（`server.py`、`lib/`、`tools/`、`tests/`、`skill/`，含生成的 `cua.py`）以 [MIT](LICENSE) 许可发布。

MIT **不覆盖**本项目所对接的 OpenAI 专有组件（`Codex Computer Use.app`、`node_repl`、`node`）：无论它们来自
本机的 Codex、`vendor/macos/` 还是 `--fetch-vendor`，都仍受 OpenAI 自己的条款约束，见 [vendor/README.md](vendor/README.md)。

## 更多文档

- [AGENTS.md](AGENTS.md) —— 不变量、布局、测试、排障手册、扩展方式
- [skill/codex-computer-use/SKILL.md](skill/codex-computer-use/SKILL.md) —— 使用方操作手册
- [vendor/README.md](vendor/README.md) —— 运行时来源、校验、刷新与许可
