# 原理与流程

这篇讲本项目**为什么这样做、一次调用是怎么走完的**。怎么用看 [README.md](README.md)，改代码看
[AGENTS.md](AGENTS.md)。

## 1. 要跨过的三道坎

Codex 桌面应用里的 Computer Use，真正干活的是 `SkyComputerUseService`：读无障碍树、截图、点击、键入。
想让别的 AI 客户端也用上它，要跨过三道坎：

| 坎                               | 现象                                                                                                                                   | 本项目的办法                                          |
| -------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------- |
| 官方 MCP 入口不能外用            | `SkyComputerUseClient mcp` 能回 `tools/list`，但任何调用都 `bootstrapTimedOut`：它在等 Codex 主程序经 Apple Event 下发 mach port | 绕过它，直接讲服务的 socket 协议                      |
| socket 校验对端签名              | 服务用`LOCAL_PEERTOKEN` 取对端审计令牌、按 `SkyIPCRequirement` 校验，未签名进程一连上就被断开                                      | 借 Codex 自带、OpenAI 签名的`node_repl` 当跳板      |
| 服务要 spawn`codex app-server` | 本机没有`codex` CLI 时一律 `-10005 codex app-server exited`                                                                        | 在服务的 PATH 最前面放一个`codex`，由内置 shim 应答 |

还有一条隐含要求：服务必须由 **launchd（LaunchAgent）** 启动。当成普通子进程拉起的话，辅助功能 / 屏幕录制权限
会记到 MCP 宿主头上，动作一律 `permissions are not granted (-10009)`。

## 2. 整体链路

```
MCP 宿主（Claude Code / Cursor / Codex…）或 shell
   │  stdio MCP，或 --call 一次性 CLI
   ▼
cua.py        工具与参数校验 · 本地授权与审计 · 服务守卫
   │  驱动 node_repl 的 js 工具，注入 bridge.js
   ▼
node_repl     OpenAI 签名 + app-group 授权，服务唯一接受的现成对端
   │  unix socket：4 字节小端长度前缀 + JSON-RPC 2.0
   ▼
computeruse.sock → SkyComputerUseService（LaunchAgent）→ 无障碍 / 截图 / 输入 → 你的 Mac
                        │  spawn `codex app-server --listen stdio://`（从服务自己的 PATH 找）
                        ▼
                  cua.py 充当的 app-server shim（取代 codex CLI，不碰凭据）
```

| 部分            | 源码                                  | 职责                                                                       |
| --------------- | ------------------------------------- | -------------------------------------------------------------------------- |
| MCP / CLI 入口  | `server.py`                         | 工具表、参数校验、动作映射、截图回传                                       |
| 服务守卫        | `lib/guard.py`                      | 安装 / 刷新 LaunchAgent、生成`codex` 包装脚本、`-10005` 自愈、找运行时 |
| node_repl 桥    | `lib/repl.py` + `lib/bridge.js`   | 起内核、注入 socket 桥、断线重连                                           |
| 授权层          | `lib/policy.py` + `lib/dialog.py` | 服务端策略 → 本地 allow / deny / ask（系统弹窗）；浏览器按网站判定        |
| app-server shim | `lib/appserver_shim.py`             | 应答服务调用的那几个方法                                                   |
| 浏览器客户端    | `lib/browser.py`                    | 直连 Chrome 扩展的 native host                                             |
| CLI 常驻进程    | `lib/daemon.py`                     | 替 `--call` 留着 node_repl 桥，连续的 CLI 调用不必每次重启服务           |

## 3. 一次调用怎么走完（以 `click` 为例）

1. 宿主发 `tools/call click {app, element_index}`。
2. **守卫**确认 socket 能连：连不上就安装 / 刷新 LaunchAgent 并 kickstart 服务。服务在最后一个客户端断开后就退出，
   所以 MCP 常驻时只走一次；CLI 靠常驻进程留着连接（见下），没有它时每次调用都走（约 0.3 秒；距上次启动不足 1 秒时
   launchd 会再压 1 秒）。
3. **首次调用**起 `node_repl` 内核并注入 `bridge.js`，再用一个真实请求探活——`ping` 通不代表服务能用。探活报
   `-10005` 就换上 shim 重启服务。
4. **授权**：先问服务这个 app 的策略，`forbidden` / `denied` 直接拒；再过本地策略（见第 6 节）。
5. **执行**：发 `ComputerUseIPCAppPerformActionRequest`。服务说还没开会话，就先读一次状态开会话，再重试一次。
6. **收尾**：写审计日志（输入类工具只记长度，超过 1 MB 滚到 `.1`），结果回给宿主；带 `observe: true` 的动作再读一次
   状态一并返回。`get_app_state` 的截图作为图片块回传，CLI 模式落盘成文件路径，只留最近 `screenshots_keep` 张。
   无障碍树回传前把值里的换行转成 `\n`，保证一行一个节点。

**CLI 的常驻进程**（`lib/daemon.py`）。`--call` 先连 `<state>/daemon.sock`，把工具名和参数交过去；没有人监听就用
`--daemon` 起一个自己，再交。常驻进程里跑的是同一套第 4–6 步，所以它只省掉第 2、3 步的启动开销（首次 1–2 秒，之后
约 0.1 秒）。为了不让它变成绕开授权的口子：

- socket 权限 0600，两端都用 `LOCAL_PEERCRED` 确认对方是同一个用户；
- 请求带着"会影响调用结果的环境变量"和"程序文件"的摘要，对不上就不服务（后者还会让旧进程退出）；
- 每个请求都重读策略文件，内存里的审批不留到下一个请求，标签页不能跨请求占用——和分开的进程能做的事一样；
- 一次只服务一个请求，其余的立刻被拒，由调用方在自己进程里照老办法执行。所以它正弹着审批框时，后来的调用仍会撞上
  审批锁文件；
- 空闲 10 分钟（`CUA_DAEMON_IDLE`）或程序文件变了就退出，`0` 表示不用它。

## 4. app-server shim

服务每个阶段都会新起一个 `codex app-server`，而且只调用 5 个方法：`initialize`、`getAuthStatus`、`account/read`、
`configRequirements/read`、`config/read`（外加 `initialized` 通知）。成功的 UI 动作也不会引入新方法。

- shim 按真实 CLI 的响应形状应答这 5 个；默认 `unauthenticated`，**不读** `~/.codex/auth.json`。
- `CUA_APPSERVER=codex` 可切回真实 CLI 做对照。
- 包装脚本生成在 `<state>/bin/codex`，它 exec 的还是 `cua.py` 本身：同一个文件被当 `codex` 调用时就进入 shim 模式。
- 只有 LaunchAgent 的 `EnvironmentVariables` 能把 PATH 传进服务（`open --env`、`launchctl setenv` 都无效）。
  PATH 的基础部分是固定的，所以无论谁来调用，写出的 plist 都一样，不会反复重启服务。

## 5. 浏览器链路

Computer Use 服务里没有任何浏览器请求，浏览器能力来自 Codex / ChatGPT 的 Chrome 扩展：

```
cua.py → node_repl → /tmp/codex-browser-use/<uuid>.sock（extension host：浏览器拉起的 native messaging 进程）
       → 浏览器扩展 → 你的标签页
```

- **为什么直连 host**：插件自带的 `browser-service` 不把浏览器后端交给独立启动的运行时（实测
  `agent.browsers.list()` 始终为空），所以直接跟 host 讲 JSON-RPC（同样是 4 字节长度前缀）。host 也校验对端
  签名，所以同样要经 `node_repl`。
- **找 host**：目录里多是死文件，还混着别的运行时的 socket，所以用 `lsof` 找出由 host 进程持有的那个。**不能用
  connect 去探**：host 只服务一个连接，连接一断它就退出。
- **读、点、跳转都走 CDP**：`claimUserTab → attach → executeCdp(Runtime.evaluate / Page.navigate) → detach → turnEnded`。
- **占用只能靠 `turnEnded` 释放**：每次调用用一个临时会话，结束时释放；`browser_claim_tab` 另开持有会话，
  `browser_release` 或进程退出（含 SIGTERM）时释放。进程被 `kill -9` 留下的残留，在浏览器里重新加载一次扩展即可清掉。
- **侧边栏可以关**：关着时扩展的 service worker 会被挂起，host 每十几秒换一个 socket；这类错误会自动重试
  （点击除外，免得响应丢了点两次）。
- **不需要登录，也不需要桌面应用运行**：桌面应用只负责注册 native host 清单和插件缓存。

## 6. 授权怎么判定

**App**（桌面工具、`focus_app`）：

```
服务端 forbidden / denied ──→ 拒（本地放不开）
本地 deny ─────────────────→ 拒
本地 allow / 已记住的审批 ──→ 放
mode：open 放 · ask 弹窗问用户 · allowlist 拒，并告诉你怎么放行
```

**`ask` 的弹窗**（`lib/dialog.py`）：由 `osascript` 弹出系统对话框，按钮是「拒绝 / 允许 30 分钟 / 始终允许」，
默认按钮是「拒绝」，回车、Esc、超时（默认 120 秒）都算拒绝。两种允许都写进 `approvals.json`（临时的记成
`{"until": 到期时间}`，时长取 `approvals.temporary_minutes`），CLI 一次一进程也能共用，过期后再问。弹窗期间会写一个锁文件，**所有** cua.py 进程在授权这一步
直接拒绝，所以 agent 没法用本项目的工具去点自己的审批。策略里 `approvals.prompt` 设为 `client` 时改用 MCP 客户端内的
询问（elicitation），客户端不支持就仍回落到弹窗。

**浏览器**（服务端不管浏览器）：取标签页**自己的 URL** 的域名，依次对照策略里的 `browser.deny` →
`write` / `read` → 已记住的审批 → `mode`。`write` 包含 `read`；跳转要求当前站点和目标站点都可写。判定之后还会复核：
读到的页面已经换了站点就重新判定；点击前在页面里确认域名没变才点；跳转后落到不可读的站点就不回传标题。

**不校验**：只读的 `list_apps`、`frontmost_window`、`browser_status`，以及清理动作 `browser_release`
（策略收紧了也要能把标签页还回去）。

## 7. 运行时从哪来、怎么验

需要三个 OpenAI 组件：`Codex Computer Use.app`（服务）、`node_repl`（受信对端）、`node`（JS 运行时）。
拷贝出来的副本与原件等价：签名、entitlement、Designated Requirement 都随文件走，TCC 按 bundle id + 代码要求记录、
与路径无关。

- `--fetch-vendor` 从 OpenAI 的 Sparkle 分发源下载 `ChatGPT-darwin-arm64-<版本>.zip`，**先**用 app 内嵌的
  `SUPublicEDKey` 对归档字节做 Ed25519 验签（macOS 自带的 LibreSSL 没有 Ed25519，项目自带实现），再解包。
- `--fetch-vendor` 与 `--install-vendor` 都要求每个组件通过 `codesign --verify --strict`，且 TeamIdentifier 为
  `2DC432GLL2`；结果写进 `provenance.json`。
- 易踩点：官网下载页的 `ChatGPT.dmg` 是 ChatGPT 应用，不含这些组件；分发源目前只发布 arm64。

查找顺序与手动提取见 [vendor/README.md](vendor/README.md)。

## 8. 单文件产物

`tools/build-single-file.py` 把 `server.py`、`lib/*.py`、`lib/bridge.js` 以**可读的原始字符串**嵌进
`skill/codex-computer-use/bin/cua.py`。同一个文件既是 MCP server / CLI，也是服务眼里的 `codex`；
`--unpack DIR` 能逐字节还原全部源码，供审阅。

## 9. 能力边界

| 能力                      | 结论       | 原因                                                                                       |
| ------------------------- | ---------- | ------------------------------------------------------------------------------------------ |
| 按窗口截图、窗口串流      | 做不了     | 服务的截图请求只收`{app, disableDiff}`，`get_app_state` 只能拿到 key window            |
| 把窗口带到前台            | 本地做     | 服务的`AppModify` / `AppStart` 都不改前台；`focus_app` 用本地 `open`，再让服务复核 |
| 在后台操作                | 看 app     | 原生 app 在后台照常读写；Electron 在后台时动作落地，但树和截图是旧的，要先调到前台     |
| 事件流（Record & Replay） | 做过，已删 | 只写进服务缓存文件、不往 socket 推，停止请求的载荷也试不出来                               |
| 麦克风录音、电脑历史      | 做过，已删 | agent 用不了产出，却多了录音、录屏、删记录的口子                                           |
| 信息（Messages）          | 没做       | 会读用户短信，隐私风险最大                                                                 |
| 查询 TCC 权限状态         | 做不了     | 相关请求在这版服务里不可达，只能从动作失败时的`-10009` 推断                              |
