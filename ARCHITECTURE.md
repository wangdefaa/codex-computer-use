# 原理与流程

这篇讲本项目**为什么这样做、一次调用是怎么走完的**。怎么用看 [README.md](README.md)，改代码看
[AGENTS.md](AGENTS.md)，量出来的细节在 [FINDINGS.md](FINDINGS.md)。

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
   │  stdio MCP · --call 命令行 · 本机上的 HTTP MCP（要自己打开，见第 3 节末）
   ▼
cua           工具与参数校验 · 本地授权与审计 · 服务守卫
   │  驱动 node_repl 的 js 工具，注入 bridge.js
   ▼
node_repl     OpenAI 签名 + app-group 授权，服务唯一接受的现成对端
   │  unix socket：4 字节小端长度前缀 + JSON-RPC 2.0
   ▼
computeruse.sock → SkyComputerUseService（LaunchAgent）→ 无障碍 / 截图 / 输入 → 你的 Mac
                        │  spawn `codex app-server --listen stdio://`（从服务自己的 PATH 找）
                        ▼
                  `cua app-server`：同一个二进制当替身（取代 codex CLI，不碰凭据）
```

`cua` 是 Swift 写的一个可执行文件，装在 `CUA Console.app/Contents/MacOS/` 里；库是 `app/Sources/CUAEngine`。
`bridge.js` 跑在 OpenAI 签名的 `node_repl` 里，换不成 Swift，编进了二进制。

| 部分            | 源码（`app/Sources/CUAEngine/`）                    | 职责                                                                       |
| --------------- | --------------------------------------------------- | -------------------------------------------------------------------------- |
| 命令行、工具    | `CommandLine`、`Tools`、`Service`、`StateText`      | 工具表、参数校验、动作映射、截图回传、树的整理                             |
| MCP             | `MCP`（分发和 stdio）、`HTTP`、`HTTPServer`         | 两种传输走同一份分发                                                       |
| 服务守卫        | `Guard`                                             | 安装 / 刷新 LaunchAgent、生成 `codex` 包装脚本、`-10005` 自愈、找运行时    |
| node_repl 桥    | `NodeRepl` + `bridge.js`                            | 起内核、注入 socket 桥、断线重连                                           |
| 授权层          | `Policy`、`Dialog`、`BrowserPolicy`                 | 服务端策略 → 本地 allow / deny / ask（弹窗）；浏览器按网站判定             |
| app-server 替身 | `AppServerShim`                                     | 应答服务调用的那几个方法                                                   |
| 浏览器          | `Browser`、`BrowserClient`、`BrowserTools`          | 直连 Chrome 扩展的 native host                                             |
| CLI 常驻进程    | `Daemon`                                            | 替 `--call` 留着 node_repl 桥，连续的 CLI 调用不必每次重启服务             |
| 运行时          | `Vendor*`                                           | 发布源、下载、验签、换入、恢复                                             |
| 管理接口        | `Manage`                                            | 策略、审批、状态的读写：`cua --manage` 和 CUA Console 走的同一段代码       |
| 管理界面        | `app/Sources/CUAConsole`                            | 给人用的窗口：链接这个库，改策略、看日志、管审批、换运行时、画授权弹窗、画中画 |

## 3. 一次调用怎么走完（以 `click` 为例）

1. 宿主发 `tools/call click {app, element_index}`。
2. **守卫**确认 socket 能连：连不上就安装 / 刷新 LaunchAgent 并 kickstart 服务。服务在最后一个客户端断开后就退出
   （从没被连过的，约 5 分钟后自己退出），所以 MCP 常驻时只走一次；CLI 靠常驻进程留着连接（见下），没有它时每次
   调用都走（约 0.3 秒；距上次启动不足 1 秒时 launchd 会再压 1 秒）。
3. **首次调用**起 `node_repl` 内核并注入 `bridge.js`，再用一个真实请求探活——`ping` 通不代表服务能用。探活报
   `-10005` 就换上 shim 重启服务。
4. **授权**：先问服务这个 app 的策略，`forbidden` / `denied` 直接拒；再过本地策略（见第 6 节）。
5. **执行**：发 `ComputerUseIPCAppPerformActionRequest`。服务说还没开会话，就先读一次状态开会话，再重试一次。
6. **收尾**：写审计日志（输入类工具只记长度，超过 1 MB 滚到 `.1`），结果回给宿主；带 `observe: true` 的动作再读一次
   状态一并返回。`get_app_state` 的截图作为图片块回传，CLI 模式落盘成文件路径，只留最近 `screenshots_keep` 张。
   无障碍树回传前把值里的换行转成 `\n`，保证一行一个节点。`get_app_state` 带 `query` / `max_elements` 时向服务要整棵树，
   引擎只留匹配的行和它们的上级，编号不动，少了多少写在一行 `[…]` 里。
7. **出错**：服务或去服务路上的失败，出路已知的在报错后面加一行 `Hint:`，下一步是只读调用的再加一行 `Next:`
   （`Hints.table`）。策略拒绝不加；审计里记的是不带提示的原因。

**CLI 的常驻进程**（`Daemon`）。`--call` 先连 `<state>/daemon.sock`，把工具名和参数交过去；没有人监听就用
`--daemon` 起一个自己，再交。常驻进程里跑的是同一套第 4–6 步，所以它只省掉第 2、3 步的启动开销（首次 1–2 秒，之后
约 0.1 秒）。为了不让它变成绕开授权的口子：

- socket 权限 0600，两端都用 `LOCAL_PEERCRED` 确认对方是同一个用户；
- 请求带着"会影响调用结果的环境变量"和"程序文件"的摘要，对不上就不服务（后者还会让旧进程退出）；
- 每个请求都重读策略文件，内存里的审批不留到下一个请求，标签页不能跨请求占用——和分开的进程能做的事一样；
- 一次只服务一个请求，其余的立刻被拒，由调用方在自己进程里照老办法执行。所以它正弹着审批框时，后来的调用仍会撞上
  审批锁文件；
- 空闲 10 分钟（`CUA_DAEMON_IDLE`）或程序文件变了就退出，`0` 表示不用它。

stdio 的 MCP 会话不退出，但空闲 10 分钟（`CUA_STDIO_IDLE`）会放开服务，下一次调用再连：有人连着，服务装在目标应用上
的事件 tap 就一直留着。

**HTTP 传输**（`cua --http`，默认关）。给只会按网址登记 MCP server 的客户端：一个常驻的 `cua` 默认在 `127.0.0.1:47318` 上应答
`POST /mcp`，和 stdio 走同一份分发，授权、弹窗、审计都在这个进程里。`cua --install-http` 把它装成 LaunchAgent
（`com.codex-computer-use.http`），`--remove-http` 卸掉并删令牌。它是通到「能点能打字」的一扇新门，所以开得很窄：

- 默认只绑 IPv4 的 `127.0.0.1`，用户可以用 `--bind` 换成本机的另一个 IPv4 地址（`0.0.0.0` 是全部），从不绑 IPv6；
  `Host` 必须恰好是「连接落在的地址:<端口>」，域名一律不认，带 `Origin` 的请求一律拒绝（浏览器发的都带），
  从不回 `Access-Control-*`；
- 每个请求都要 `Authorization: Bearer <令牌>`。令牌在 `<state>/http-token` 里：默认是 32 字节随机数，也可以由用户
  自己定（`--set-http-token`，从标准输入读）。文件 0600，不进 plist、参数、环境变量和日志；
- 一个连接一个请求，10 秒内交不完就关；最多 16 个连接、8 个排队；到引擎的请求一次一个；
- 被拒的请求只在审计里留计数，不留内容。

它挡不住的写在 [SECURITY.md](SECURITY.md)：服务端不向客户端证明自己，没在跑的时候端口可以被别人占；绑到
`127.0.0.1` 以外就是网络上的明文 HTTP。

## 4. app-server shim

服务每个阶段都会新起一个 `codex app-server`，而且只调用 5 个方法：`initialize`、`getAuthStatus`、`account/read`、
`configRequirements/read`、`config/read`（外加 `initialized` 通知）。成功的 UI 动作也不会引入新方法。

- 替身按真实 CLI 的响应形状应答这 5 个：`getAuthStatus` 回空 token，`account/read` 回没有账号。代码里没有读
  `~/.codex/auth.json` 的地方。
- 包装脚本生成在 `<state>/bin/codex`，它 exec 的是 `cua` 自己（第一个参数是 `app-server` 时就是替身）。
- 只有 LaunchAgent 的 `EnvironmentVariables` 能把 PATH 传进服务（`open --env`、`launchctl setenv` 都无效）。
  PATH 的基础部分是固定的，所以无论谁来调用，写出的 plist 都一样，不会反复重启服务。

## 5. 浏览器链路

Computer Use 服务里没有任何浏览器请求，浏览器能力来自 Codex / ChatGPT 的 Chrome 扩展：

```
cua → node_repl → /tmp/codex-browser-use/<uuid>.sock（extension host：浏览器拉起的 native messaging 进程）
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

**应用**（桌面工具、`focus_app`）：

```
服务端 forbidden / denied ──→ 拒（本地放不开）
管理界面、agent 的宿主 ────→ 拒（写死，策略和审批都放不开，也不弹窗）
本地 deny ─────────────────→ 拒
本地 allow / 没到期的临时放行 → 放
mode：open 放 · ask 弹窗问用户 · allowlist 拒，并告诉你怎么放行
```

**agent 的宿主**（`Hosts`）：agent 自己的授权框显示在它所在的应用里，能点那个应用就能给自己放行。所以两类应用永远
不驱动：

- 一份固定名单：专门跑 agent 的应用（Claude、Codex……）和终端。编辑器不在里面，它们平时是普通目标。
- 调用方父进程链经过的应用包，进程在几层 `.app` 里就算几个。编辑器承载着 agent 时就是这样被挡住的。

链是谁的：stdio 会话和一次性调用是 `cua` 自己这条；常驻进程替很多调用方干活，每个请求从内核取对端的 pid
（`LOCAL_PEERPID`）再往上走；HTTP 的调用方不是本机进程，只有名单。链要一直走到 launchd 才算数：中途有进程查不到，
就是「不知道宿主是谁」，这时什么应用都不驱动（常驻进程则不接这个请求，让调用方自己跑、按自己的链判）。它防的是 agent
顺手或被网页怂恿去点自己的授权框，防不住存心绕开的（[SECURITY.md](SECURITY.md)）。

**`ask` 的弹窗**（`Dialog`）：

- 按钮是「拒绝 / 允许 30 分钟 / 始终允许」。默认按钮是「拒绝」，回车、Esc、超时（默认 120 秒）都算拒绝。
- 窗口由 CUA Console 画：`CUAConsole --approve`，问题走 stdin，回答是 stdout 上的一行 JSON。没装它，或者它没给出四种
  回答之一（起不来、崩了、输出不认识），就回落到 `osascript` 的系统对话框。画窗口的进程不做决定，也不写文件。
- 「始终允许」写进策略文件的名单，和手写进去的没有区别；「允许 N 分钟」记进 `approvals.json`，带到期时间，各个进程
  共用。`approvals.persist` 关着或策略文件改不了时，只记在当前进程的内存里。
- 弹窗期间有一个锁文件，**所有** `cua` 进程在授权这一步直接拒绝，所以 agent 没法用本项目的工具去点自己的审批。

**浏览器**（服务端不管浏览器）：取标签页**自己的 URL** 的域名，依次对照 `browser.deny` → `write` / `read` → 已记住的
审批 → `mode`。`write` 包含 `read`；跳转要求当前站点和目标站点都可写。判定之后还会复核：读到的页面已经换了站点就重新
判定；点击前在页面里确认域名没变才点；跳转后落到不可读的站点就不回传标题。

**把浏览器当应用操作**：这条路不走浏览器工具，只有 `browser.deny` 管得到。服务每次返回浏览器的状态都带着
`observedHostnames`（当前标签页的顶层页面和所有内嵌框架的域名），其中有被禁的，就不把树和截图交出去；MCP 会话里之后
对这个浏览器的动作也被拒，直到再读时已经是别的页面。命令行一次一个进程，记不住，只拦读。

**不校验**：只读的 `list_apps`、`frontmost_window`、`browser_status`，以及清理动作 `browser_release`（策略收紧了也要能
把标签页还回去）。

**策略随改随生效**：命令行每次调用都重读策略文件；MCP 会话在每次工具调用前比对策略文件和 `approvals.json` 的修改时间，
变了就重读，读不了就停用全部工具，直到文件修好。

**管理界面（CUA Console，`app/`）**是这些文件的图形编辑器，不是第二个引擎。它链接同一个库，读写在自己的进程里做；
要装 LaunchAgent、要起服务的事，交给包里那个 `cua`：

```
CUA Console ──▶ Manage.run（进程内）  paths | status | policy-get | policy-set | approvals | approval-revoke
                   │                  | vendor | vendor-feed
                   │  policy-set 先按启动时的同一套规则校验，再原子写入；写坏的存不进去
                   ▼
              policy.json · approvals.json            （日志和截图 app 直接只读）

CUA Console ──▶ Vendor.fetch / install / restore（进程内）
                   │  下载、验签、替换都是引擎的代码；app 只显示进度
                   ▼
              ~/.codex-computer-use/vendor/macos      （被替换的一份留作 macos.previous）

CUA Console ──▶ 包里的 cua  --preflight | --stop-daemon | --install-agent | --install-http | --remove-http
                            | --set-http-token | --new-http-token

cua ──▶ CUAConsole --approve        （ask 模式的弹窗；问题走 stdin，回答走 stdout）

audit.jsonl ──▶ CUA Console ──▶ ScreenCaptureKit ──▶ 画中画浮窗
              （只读：正在操作哪个应用）   （采那个应用的窗口，画面不落盘）
```

它不连 Computer Use 服务，包里也没有 OpenAI 的组件。系统权限只有画中画要一样（屏幕录制，默认关着）：引擎操作后台
窗口时，它从审计日志得知是哪个应用，自己采那个窗口显示在浮窗里，不向服务和引擎要任何东西。反过来，Computer Use **永远不操作它**：
`authorize()` 里对它的 bundle id 写死拒绝，排在本地 deny 之前，`open` 模式、白名单、已记住的审批都放不开——否则 agent
点几下这个窗口就能给自己放行。授权弹窗是同一个可执行文件、同一个 bundle id，也在这条拒绝之内。

**所有东西在一个目录里**：`~/.codex-computer-use/`——`policy.json`、`approvals.json`、`audit.jsonl`、`screenshots/`、
日志、`bin/codex` 包装脚本、常驻进程的 socket、HTTP 的令牌，`vendor/` 下面是运行时。没有放在 `~/.config`，是因为运行时是两百兆
OpenAI 的二进制，不该混在会被同步、会被提交的 dotfiles 里。

## 7. 运行时从哪来、怎么验

需要三个 OpenAI 组件：`Codex Computer Use.app`（服务）、`node_repl`（受信对端）、`node`（JS 运行时）。
拷贝出来的副本与原件等价：签名、entitlement、Designated Requirement 都随文件走，TCC 按 bundle id + 代码要求记录、
与路径无关。

- `--fetch-vendor` 从 OpenAI 的 Sparkle 分发源下载 `ChatGPT-darwin-arm64-<版本>.zip`，**先**用 app 内嵌的
  `SUPublicEDKey` 对归档字节做 Ed25519 验签（CryptoKit），再解包。
- `--fetch-vendor` 与 `--install-vendor` 都要求每个组件通过 `codesign --verify --strict`，且 TeamIdentifier 为
  `2DC432GLL2`；结果写进 `provenance.json`。
- 易踩点：官网下载页的 `ChatGPT.dmg` 是 ChatGPT 应用，不含这些组件；分发源目前只发布 arm64，只保留近期的构建。
- 归档的 Ed25519 验签没有跳过的开关，发布源条目不带签名就拒绝；公钥钉在 `Vendor.swift` 里。
- 运行时只在 `~/.codex-computer-use/vendor/macos` 找。替换时旧的一份改名留在旁边的 `macos.previous`，
  `--restore-vendor` 把两份对调。

想自己核对一遍签名：

```bash
V="$HOME/.codex-computer-use/vendor/macos"
codesign --verify --deep --strict --verbose=2 "$V/Codex Computer Use.app"
codesign -dv --verbose=2 "$V/bin/node_repl"        # TeamIdentifier 应为 2DC432GLL2
```

这些组件是 OpenAI 的专有软件，受 OpenAI 自己的条款约束：本仓库不提交它们，发布的 app 里也不带。

## 8. 发行形态

一个 app 和一个文本目录：

- **`CUA Console.app`**：`Contents/MacOS/` 里是界面 `CUAConsole` 和引擎 `cua`，都由 `tools/build-app.sh` 从 `app/` 这个
  Swift 包构建；`Contents/Resources/skill/` 里是下面那个目录的拷贝。包只做临时签名，没有公证：
  浏览器下载的要先去掉隔离标记，`tools/install.sh` 从终端下载就不带。不带 OpenAI 的任何组件。
- **`skill/codex-computer-use/`**：给 agent 的 `SKILL.md`、`reference/`，和一个十来行的 `bin/cua`（`sh`）。它不是引擎，
  只负责找到引擎再 `exec`：`$CUA_BIN` → 自己所在的 app 包 → `~/Applications` → `/Applications`。所以目录里没有二进制，
  可以软链进 `~/.claude/skills`、可以同步，但要用它得先装 app。
- **CI**（`.github/workflows/`）：推送和 PR 时构建 app，跑 `cua --selftest`、`tests/smoke.py --offline`（不需要运行时和
  服务的那部分）和界面的自检；推 `v*` 标签时把 app 打包发到 Release。

## 9. 能力边界

| 能力                      | 结论       | 原因                                                                                       |
| ------------------------- | ---------- | ------------------------------------------------------------------------------------------ |
| 按窗口截图、窗口串流      | 做不了     | 服务的截图请求只收`{app, disableDiff}`，`get_app_state` 只能拿到 key window            |
| 把窗口带到前台            | 本地做     | 服务的`AppModify` / `AppStart` 都不改前台；`focus_app` 用本地 `open`，再让服务复核 |
| 在后台操作                | 看 app     | 原生 app 在后台照常读写；Electron 在后台时动作落地，但树和截图是旧的，要先调到前台     |
| 事件流（Record & Replay） | 做过，已删 | 只写进服务缓存文件、不往 socket 推，停止请求的载荷也试不出来                               |
| 麦克风录音、电脑历史      | 做过，已删 | agent 用不了产出，却多了录音、录屏、删记录的口子                                           |
| 信息（Messages）          | 没做       | 会读用户短信，隐私风险最大                                                                 |
| 查询 TCC 权限状态         | 做不了     | 相关请求在这版服务里不可达；CUA Console 按日志里最近一次操作或 `-10009` 推断             |
| 虚拟光标                  | 管不了     | 是服务自己画的窗口，排在目标窗口正上方：目标在后台、被别的窗口盖住时就看不见             |
| 画中画                    | 界面自己做 | 服务里那套要由 Codex 桌面版经 XPC 来画，用不上；CUA Console 拿屏幕录制权限自己采，默认关 |

## 10. 从 Python 到 Swift

引擎原来是 Python 写的（`skill/…/engine/`，入口 `cua.py`），分四个阶段换成了 Swift，为的是去掉对 Python 的依赖、
让界面直接调库、能加 HTTP 传输。链路一直没变（第 2 节）。

| 阶段 | 内容 |
| --- | --- |
| 1 | 拆成库 + 命令行；守卫、替身、桥接、策略判定、审计；`--preflight`、`--status`、`get_app_state`、`list_apps` |
| 2 | 审批弹窗（含改写策略文件）、其余 app 工具、MCP stdio、`--call` 的常驻进程 |
| 3 | 浏览器、运行时下载与验签、`--manage`；CUA Console 改调库 |
| 4 | 录下 Python 引擎的回答，删掉它；`cua` 进 app 包；HTTP 传输 |

两个引擎并存的那段时间，它们写同一个 LaunchAgent、同一份审计日志和审批文件、认同一把审批锁，所以逐项对照过：常量、
plist 字节、`bridge.js`、策略文件怎么读怎么改写、放行还是拒绝及措辞、弹窗文案、替身的应答、树的整理、工具目录、每个工具
对着同一份假服务发出的请求 / 回答 / 审计、一整段 MCP 会话、常驻进程互相让位、站点判定、浏览器工具对着假 host、
`--manage` 的回答和写出的文件、运行时的挑选 / 验签 / 换入。

删 Python 之前，这些对照里 Python 那一侧的回答录进了 `tests/reference/*.json`（22 个文件，一万六千多个值）。
`tests/smoke.py --offline` 现在拿 Swift 引擎和这份记录比：行为变了它就红。是有意改的，读过差异后用 `--bless` 把记录
换成新的回答。所以代码里还留着 `PyJSON`、`PythonText` 这样的名字：磁盘上那些文件的格式，当初是照 CPython 的写法定的。
