# AGENTS.md — 维护者与 AI agent 须知

面向**改动本项目**的人或 agent。原理看 [ARCHITECTURE.md](ARCHITECTURE.md)，使用看 [README.md](README.md)，
技能看 [SKILL.md](skill/codex-computer-use/SKILL.md)。本项目不重写引擎，只找对接缝：

```
宿主 → server.py（工具/策略/守卫）→ node_repl（签名跳板）→ unix socket → SkyComputerUseService
SkyComputerUseService → 从自身 PATH 解析 codex app-server → 命中本项目的 shim（取代 codex CLI）
```

## 1. 硬性不变量

| #  | 不变量 | 违反后果 |
| -- | --- | --- |
| 1  | `config.API_VERSION == "CodexComputerUseIPC-5"` 是协议版本唯一真相源（`lib/repl.py` 用它填充 `lib/bridge.js` 的 `__API_VERSION__`） | `-10013 incompatibleClientVersion`，所有请求失败 |
| 2  | **必须**经 `node_repl` 连 socket；不要自签名、注入 entitlement 或改校验 | 裸进程被 `LOCAL_PEERTOKEN` + `SkyIPCRequirement` 拒掉 |
| 3  | 服务**必须**由 launchd（LaunchAgent）启动，不能作为普通子进程 | TCC 把权限归因到宿主 → `permissions are not granted` |
| 4  | shim 默认 `CUA_SHIM_AUTH=unauthenticated`，**不读** `~/.codex/auth.json` | 未经授权接触用户凭据 |
| 5  | 日志、踪迹、异常**不得**写入 token / 参数 / 结果 | 凭据泄露（已发生过，见 §6） |
| 6  | `lib/*.py`、`lib/bridge.js`、`server.py` 中**不得出现 `'''`**，文件不得以反斜杠结尾 | 打包器用 `r'''…'''` 内嵌源码，构建报错 |
| 7  | `skill/codex-computer-use/bin/cua.py` 是**生成物**，不要手改；也只有这**一个**可运行产物，别再加第二套启动器 | 下次打包被覆盖；两种形态漂移 |
| 8  | 不得修改、裁剪、重打包或重签名任何 OpenAI 组件（含 `Codex Computer Use.app` 内任何文件） | `CodeResources` 失效，Designated Requirement 破坏 |
| 9  | 不得绕过服务端的 `forbidden` / `denied` 判定 | 安全策略失效 |
| 10 | `vendor/macos/` 是 OpenAI 专有二进制（已 gitignore）：不得提交、打包进发行版或随仓库发布；`--fetch-vendor` 取回的同样受此约束 | 构成再分发 |
| 11 | 产物内嵌**可读源码**而非压缩 / 混淆载荷，`--unpack` 必须逐字节还原 `lib/` 与 `server.py` | 失去可审计性 |

## 2. 布局

```
server.py              MCP server + CLI 入口：工具、校验、动作映射、截图回传、信号退出
lib/config.py          vendor 查找、极简 TOML、策略/状态文件
lib/guard.py           服务守卫：LaunchAgent、PATH 注入、-10005 自愈、vendor 安装、缺失提示
lib/repl.py            node_repl 客户端：启动、bridge 注入、env 净化与回退
lib/bridge.js          注入 JS 内核的 socket 桥（4B 帧 / JSON-RPC / 重连）
lib/browser.py         Chrome 扩展 host 直连客户端：标签页、正文、导航、点击、claim
lib/policy.py          授权层：服务端策略 → 本地 allow/deny/ask；浏览器按站点 read/write/deny
lib/dialog.py          ask 模式的系统审批弹窗（osascript）与"弹窗中"锁文件
lib/mcp_stdio.py       最小 MCP stdio 传输（含服务端发起的 elicitation）
lib/daemon.py          CLI 常驻进程：socket 与对端 uid 校验、设置 / 构建摘要、一次一个请求、空闲退出
lib/appserver_shim.py  codex app-server 的最小替身
lib/vendor_fetch.py    运行时的下载、提取、拷贝与校验（Ed25519 + codesign + Team ID）
tools/build-single-file.py  打包器：server.py + lib/ → 唯一产物
tools/fetch-vendor.py       vendor_fetch 的薄 CLI（默认写 <仓库>/vendor/macos）
tests/smoke.py         端到端冒烟测试（MCP、一次性 CLI、经常驻进程的 CLI）
skill/codex-computer-use/   技能包：bin/cua.py（产物）、SKILL.md、reference/
vendor/                提取出的运行时（macos/ 被 gitignore）与其说明
ARCHITECTURE.md / TOOLS.md  原理与流程 / 面向使用者的工具说明
LICENSE / SECURITY.md       MIT 许可 / 漏洞报告
```

## 3. 构建与测试

```bash
CUA="$PWD/skill/codex-computer-use/bin/cua.py"
python3 tools/build-single-file.py                                    # 改源码后重建产物
python3 tests/smoke.py --state com.apple.TextEdit --screenshots image # 单文件（交付形态）
python3 tests/smoke.py --type com.apple.TextEdit                      # 加测 type_text 矩阵（会往焦点元素里打字）
python3 tests/smoke.py --browser                                      # 加测浏览器（需扩展已连接）
"$CUA" --preflight && "$CUA" --status && "$CUA" --vendor              # 诊断三连
"$CUA" --unpack /tmp/up && diff -r lib /tmp/up/lib && diff -q server.py /tmp/up/server.py  # 须逐字节一致
```

- **必须在非沙箱 shell 里跑**：会写 `~/Library/LaunchAgents/`、`~/.config/` 并启动服务；沙箱里的
  `Operation not permitted` 是环境问题不是代码问题。
- 源码形态回归：用 `CUA_MCP_LAUNCHER` 指向一个 `exec python3 server.py "$@"` 的包装脚本再跑 smoke。
- smoke 断言"shim 踪迹必须增长"；功能正常但此项失败，先查是否被切成了 `CUA_APPSERVER=codex`。这一项只在一次性路径
  （`CUA_DAEMON_IDLE=0`）上断言：经常驻进程的调用不重启服务，踪迹不会长。
- smoke 自己做的回归：产物 `--unpack` 后与源码逐字节一致（产物没重建会在这里报）、树渲染的离线样例、连续 CLI 调用
  每次 <2 秒（一次性约 1.6 秒，常驻后约 0.1 秒、断言 <0.5 秒）、常驻进程逐次重读策略且拒绝 claim、带 `--state` 时
  截图一次一张且只留 `screenshots_keep` 张。跑完会 `--stop-daemon`。
- `--type` 要目标 app 开着一个可丢弃的文稿并且焦点在正文里。期望的输入方式跟着当前输入源走：ABC 下跑一遍，再**手动**
  切到拼音跑一遍（程序切换复现不出真实会话，见 §4）。
- smoke 用 `CUA_MCP_STATE_DIR` 把 LaunchAgent 指向 `<仓库>/.state/bin`；跑完用默认状态目录重跑 `"$CUA" --install-agent` 恢复。
- 换运行时版本：`tools/fetch-vendor.py --latest` → 跑冒烟 → 通过后把版本号加进 `lib/vendor_fetch.py` 的 `VERIFIED_VERSIONS`。

## 4. 已实测的事实（不必重新推导）

### CUA 服务

- **socket**：`~/Library/Group Containers/2DC432GLL2.com.openai.sky.CUAService/IPC/computeruse.sock`
  （`SKY_CUA_SERVICE_NATIVE_PIPE_PATH` 可覆盖），4 字节小端长度前缀 + JSON-RPC 2.0。
- **对端校验**：`LOCAL_PEERTOKEN` 取审计令牌，再按 `SkyIPCRequirement` 校验签名。`node_repl`（team
  `2DC432GLL2`，带 `application-groups`）满足；未签名进程连上即被断开。拷贝的二进制与原件等价。
- **接缝**：服务 spawn `<codex> app-server --listen stdio://`，`codex` 从**服务自己的 PATH** 解析
  （`CodexCLIExecutableLocator`）。app-server 方法面封闭，只有 5 个：`initialize`、`getAuthStatus`、`account/read`、
  `configRequirements/read`、`config/read`（外加 `initialized` 通知）；服务每个阶段新起一个进程。
- Codex 主程序**不需要运行**；遗留的 `SkyComputerUseClient mcp` **无法**被外部复用（`bootstrapTimedOut`）。
- **生命周期跟连接走**：最后一个 node_repl 断开，服务立刻 `exit(0)`、socket 消失。MCP 常驻时一直在
  （一次调用 0.01–0.3 秒）；一次性的 CLI 调用每次都重新拉起（kickstart 约 0.02 秒，socket 约 0.2 秒就绪，`list_apps`
  整次约 0.6 秒）。CLI 默认把请求交给常驻进程（见"CLI 常驻进程"），它替 CLI 留着这条连接，之后每次约 0.1 秒。
- **launchd 节流**：两次启动的最小间隔是 `ThrottleInterval`，默认 10 秒，plist 里写 `guard.SERVICE_THROTTLE_S = 1`。
  1 是下限（写 0，`launchctl print` 仍是 `minimum runtime = 1`），且按整秒算：距上次启动不足 1 秒再 kickstart 会阻塞
  整 1 秒，所以紧挨着的连续 CLI 调用约 1.6 秒，隔开 1 秒以上的约 0.6 秒。节流记录只在
  `/private/var/log/com.apple.xpc.launchd/launchd.log`（`service spawn deferred by N seconds due to throttle`），
  `log show` 里没有。
- **动作载荷**：`ComputerUseIPCAppPerformActionRequest` 的 `action` 是 Swift 带关联值的枚举，按
  `{"<case>": {...}}` 编码，无标签关联值写成 `_0`（`{"type": {"_0": "…"}}`）。`paste` 为
  `{"paste": {"text": "…", "format": "text|md|html"}}`，两个字段都必填；失败时报
  `Timed out waiting for the application to read the clipboard`（目标没聚焦或不接受粘贴），结束后服务还原剪贴板。
- **`type` 只敲得出当前键盘布局上有的字符**：CJK、emoji、带重音的字母在 ABC 和拼音下都被静默丢掉（`café` → `caf`），
  `€ £ © — …` 这类 Option 组合能出的可以。按键还会过目标 app 的自动大写 / 自动纠错（TextEdit：`hello world` →
  `Hello world`，`a  b` → `a. b`），粘贴不会。真实拼音会话里 ASCII 标点会丢（`https://` 丢冒号）；用
  `TISSelectInputSource` 程序切到拼音后，对后台 TextEdit 复现不出来，测输入法要手动切。`type_text` 的 `auto` 规则
  （`server._typing_method()`）和"粘贴没被读走时，含非 ASCII 就不回退按键"都由此而来。逐行粘贴加回车很快（3 段 0.24 秒）。
- **读输入源**用 `defaults export com.apple.HIToolbox -` 的 `AppleSelectedInputSources`：实时跟随切换，约 6 毫秒；
  `InputSourceKind` 有 `Keyboard Layout` / `Input Mode` / `Non Keyboard Input Method`。没有在进程内调 TIS：工具调用跑在
  工作线程上，常驻进程也没有 run loop。
- **状态文本（`skyshot.text`）的格式**：全量是 `Window: "…", App: ….`、节点行（`\t`×深度 + 编号 + 空格，0 深度的根不止
  一个，如 `menu bar`）、一个空行、尾部；diff 是说明行、可选的 `Removed element IDs: …`、带 `~` / `+` 前缀的节点行，
  尾部前**没有**空行；无变化是 `There has been no change…`。尾部是 `The focused UI element is <该节点整行>`（直到文本
  结束），有选中文字时换成 `Selected text: ``` … ``` ` 加一段 `Note:`，有选中行时（访达）是 `Selected:`、缩进的节点行、
  空行、`Note:`，这三种尾部 diff 和 no change 里也带。多行值原样输出，且总排在该行最后（单行是
  `Value: x, ID: y`，多行变成 `ID: y, Value: …`），续行从第 0 列开始。`server._one_line_per_node()` 据此把值里的换行
  转成 `\n`：不像节点的行并进上一个节点；像节点的续行（`3 apples`）一般分不出来就原样留着，只有焦点元素能靠尾部
  那份完整副本精确还原。
- **每次读状态都会推进 diff 基线**，全量读也算：动作后悄悄读一次，调用方下一次 `get_app_state` 只会看到 no change。
  所以 `verified` 只跟着 `observe: true` 做（状态一并返回），不要改成默认回读。
- **取字段形状的方法**（比猜 JSON 可靠）：解析服务二进制的 `__TEXT,__swift5_fieldmd` + `__swift5_reflstr` +
  `__swift5_typeref`。记录头 16 字节（`mangledTypeName`、`superclass`、`kind:u16`、`fieldRecordSize:u16`、
  `numFields:u32`），每个字段 12 字节，**字段名指针在 +8**（相对自身，指向 reflstr），类型指针在 +4；
  `xcrun swift-demangle` 解类型名。
- **窗口级**：`ComputerUseIPCFrontmostWindowRequest {}` → `{bundleIdentifier, name, windowTitle}`。
  `ComputerUseIPCAppGetSkyshotRequest` 只收 `{app, disableDiff}`（多传 `overrideScreenshotWindowID` 会被忽略），
  所以 `get_app_state` 是 key window 粒度。`AppModify activate|deactivate` / `AppStart` 不改前台，`focus_app`
  因此走本地 `open -b` 再用 FrontmostWindow 复核。
- **请求面**：服务共 37 个 `ComputerUseIPC*Request`，现用 5 个（list_apps / get_skyshot / policy / perform_action /
  frontmost_window）。`AppUsageRequest`、`PermissionRequest` 回 `-10003`，`CalendarPlaceholderRequest` 回
  `"not_implemented"` → **TCC 状态无法经 IPC 查询**，只能从 `-10009` 推断。事件流、录音、Skysight 做过又删了，
  理由见 ARCHITECTURE.md §9，别重做。

### 后台操作

目标 app 在后台、前台是别的 app 时逐项测过；除另注明的以外，前台 app 全程没变。

- **不要求目标 app 在前台**，动作也不会把它带到前台。`frontmostApplicationChanged` 在这轮测试里一次都没出现。
- **`get_app_state` 遇到没在运行的 app 会把它启动，并且带到前台**；已在运行的不动。
- **TextEdit**：读状态、`type` / `paste`、`press_key`（含 `super+q`）、`set_value`、`select_text`、`scroll`、
  `perform_secondary_action`、坐标点击和拖拽都生效。差别在选区：后台连续做坐标双击或拖拽，选区会**累加**成不连续的
  几段（截图里好几处高亮，树里的 `Selected text` 只有第一段），前台是替换。按编号点正文区报
  `-10005 cannotClickOffscreenElement`，改用坐标。
- **访达**：按编号点行、坐标点击（单选）、滚动、`super+w` 关窗都生效。后台拖拽只选中了终点下面那一行，文件没被移动。
  对文件名字段 `set_value` 只改了无障碍树里显示的值，磁盘上没改名。
- **Electron（VS Code）第一次读只有空壳**：窗口、两个空 container、窗口按钮和菜单栏，紧接着（0.1 秒后）再读还是空的，
  约一分钟后的下一次读才是完整的树（两百多行）——Chromium 被查询之后才开始建无障碍树，最短要等多久没测。副作用是
  VS Code 弹出"Screen reader usage detected"并切到 Screen Reader Optimized。
- **Electron 在后台时动作照常落地，但读回来的是旧的**：窗口被前台窗口盖住时，按编号点击、坐标点击、按键、滚动都生效了，
  截图和树里的值却停在原样——`type_text` 带 `observe` 回 `verified: false`、diff 是 no change，照此重发就打了两遍。
  `focus_app` 之后 0.5 秒内读到的仍是旧画面和旧值，约 2 秒后才是真的。后台坐标双击只落了光标、没选中词（前台会选中）；
  后台拖拽没有效果；对 Monaco 编辑器 `set_value` 回 `ok` 但内容没变。
- 所以给调用方的规则是：原生 app 直接操作；Electron / 浏览器内核的 app、要靠双击或拖拽选中的操作，先 `focus_app`。
- 同一个 bundle id 装了两份（如 `/Applications` 和外置卷各一个 VS Code）时报 `Ambiguous app identifier`，传完整路径。

### 浏览器扩展 host

- **数据面**：CUA socket 里没有任何浏览器请求。浏览器能力来自 Codex 的 Chrome 插件
  （`~/.codex/plugins/cache/*/chrome/<ver>`，登记在 `~/Library/Application Support/OpenAI/Codex/chrome-native-hosts-v2.json`；
  接口清单以 `<plugin>/docs/api.json` 为准）。
- **插件 `browser-service` 那条路走不通**（别再试）：即使给 node_repl 配齐 `NODE_REPL_TRUSTED_SERVICES`、
  `NODE_REPL_REQUEST_META`（`x-codex-turn-metadata` 里要有 `session_id`/`turn_id`）、`BROWSER_USE_BACKEND_PATHS`
  等，`agent.browsers.list()` 仍返回 `[]`，失败原因被吞掉。现行实现直连 extension host。
- **会合**：扩展一连接，浏览器就拉起 native host，它绑 `/tmp/codex-browser-use/<uuid>.sock`。目录里多是死文件，
  还混着别的运行时的 socket：**只认 `lsof` 显示由 host 进程持有的**（`lib/browser.host_sockets()`），不做 connect 试探（§6）。
- **必须经 node_repl**：裸 Python 能 connect 但被 host 丢弃。协议同为 4 字节小端长度前缀 + JSON-RPC 2.0，每个请求带
  session 信封 `{session_id, turn_id, session_context:"live"}`，params 里显式给的 id（`turnEnded`）覆盖信封。
  `HELPERS` 每个内核只注入一次，JS 侧只连 Python 给的候选。
- **方法面**：`ping`、`getInfo`、`getUserTabs`、`getTabs`、`claimUserTab({tabId})`、`attach`/`detach`、
  `executeCdp({target:{tabId},method,commandParams})`、`turnEnded({session_id,turn_id})`。**没有**
  `initialize`、`executeTabRead`、`getCommittedTabUrl`、`navigate`、`closeTab`（回 `No handler registered`）；
  `executeUnhandledCommand` 的 `browser_user_*` 一律不支持。
- **读 / 导航 / 点击都走 CDP**：`claimUserTab → attach → executeCdp(Runtime.evaluate | Page.navigate) → detach →
  turnEnded`。导航后轮询 `document.readyState`；点击是 `querySelector(sel).scrollIntoView(); el.click()`。
- **claim 按 session 记账，只有 `turnEnded` 释放**（`detach` 不释放）。临时会话在 `finally` 里结束；
  `browser_claim_tab` 的持有会话由 `browser_release` 或 `server.shutdown()` → `HostClient.close()` 结束
  （MCP 退出、SIGTERM、每次 CLI 调用后都会跑）；CLI 一次一进程，直接拒绝 `browser_claim_tab`。漏掉的 claim 会让
  `claimUserTab` 一直报 `already part of browser session`，只能让用户 Reload 扩展。
- **侧边栏关着**时 MV3 worker 被挂起，host 每十几秒换 socket：`_call()` 对 "no chrome extension host is running" /
  "not connected" / "timed out waiting for" / "closed before response" 重试 5 次、间隔 1s；`browser_click` 的
  evaluate 只试 1 次，防止点两次。
- 不需要桌面应用运行、不需要登录；标签页 id 必须是**整数**（`lib/browser._tab_id()` 转换）；`chrome://`、
  Web Store、扩展页不可脚本化（`The extensions gallery cannot be scripted.`）。
- **查进程别用 `ps`**（沙箱里静默失败），用 `lsof`。`lsof -- <socket路径>` 在 macOS 27 上**匹配不到** unix socket，
  要 `lsof -nP -U -Fcn` 全量列出、按 `n` 字段对路径（`lib/browser._socket_holders()`，约 30ms）。

### 授权

- 不校验：只读的 `list_apps` / `frontmost_window` / `browser_status`，以及 `browser_release`（清理动作永不拦）。
  其余按 app（`policy.authorize()`）或按站点判定。
- **按站点**（`policy.authorize_browser(policy, level, url)`）：`browser.{read,write,deny}` 是域名列表，
  `config._browser_rules()` 归一化（小写、去尾点、贴 URL 只取 host；形状不对拒绝启动）。`write` 蕴含 `read`；
  `deny` 最先判，`*` 连非 http(s) 页也拦；`ask` 按站点弹窗，记住的审批键是 `browser:<level>:<host>`；顶层 `deny`
  里的 `"browser"` 是总开关。判定用标签页**自己的 URL**（`getUserTabs`），事后复核：读到的页面换了站点要重判，
  点击表达式带 `location.hostname` 守卫，跳转落到不可读站点就丢掉 title。审计记 host，不记完整 URL。

- **审批弹窗**（`lib/dialog.py`）：`osascript` 的 `display dialog`，参数经 `on run argv` 传入（不拼进脚本，免转义），
  默认 / 取消按钮都是「拒绝」（取消返回 `-128`），`giving up after` 超时返回 `gave-up`。脚本先 `activate`：实测弹窗期间
  `lsappinfo front` 是 `osascript`，关掉后焦点回原 app。注意 CUA 的 `FrontmostWindow` / `list_apps` **看不到**
  osascript（它不是 app 包），查前台别用它们。锁文件固定在 `~/Library/Caches/codex-computer-use/approval.lock`
  （`{pid, until}`，与 `CUA_MCP_STATE_DIR` 无关，所有进程共用），`authorize()` / `authorize_browser()` 开头检查；
  进程已死或过期即视为无锁。审批记录同时放在 `policy["_session_approvals"]`（内存）和 `approvals.json`：
  「始终允许」是 `"accepted"`，「允许 N 分钟」是 `{"until": epoch}`（`config.approval_active()` 判有效，
  `save_approval()` 顺手清掉过期项）；`persist: false` 时只进内存。每次审批结果写审计。
  文案按 `defaults read -g AppleLanguages` 选中文或英文。

### CLI 常驻进程

- `--call` 先把请求交给常驻进程（`lib/daemon.py`，就是本程序带 `--daemon` 运行），没有就自己起一个；它留着 bridge，
  服务因此不退出。实测首次约 1.0–1.7 秒（要启动服务，赶上节流就是 1.7），之后每次 0.09–0.12 秒。
- **它只是加速，一次请求能做的事与一次性调用完全相同**：`server._cmd_daemon()` 用 `one_shot=True` 建 server，每个请求先
  `refresh_policy()`——重读策略文件，内存里的审批不带到下一个请求（跨调用的审批只认 `approvals.json`，和分开的进程一样），
  `browser_claim_tab` 照旧拒绝。策略文件写坏时这次调用以退出码 1 结束，常驻进程不退出。别为了省事让它记住任何东西。
- **交不出去就自己跑**：`daemon.call()` 返回 `None` 的情况——关掉了（`CUA_DAEMON_IDLE=0`）、连不上也起不来、正忙、设置不同
  ——调用方都在本进程里按一次性路径执行。常驻进程一次只服务一个请求，其余立刻回 `busy`；所以它弹着审批框时，后来的
  调用落到一次性路径，被审批锁文件拦下（实测：第二个 `get_app_state` 和 `click` 都报 `An approval dialog is waiting`，
  `list_apps` 照常）。锁文件的语义没动。
- **对端与设置**：socket 是 `<state>/daemon.sock`，bind 前 `umask(0o177)`，一出现就是 0600；两端都用 `LOCAL_PEERCRED`
  （`getsockopt(0, 1, 76)` → `xucred`，取 `version` 和 `uid`）确认对方是同一个用户。请求带两个摘要：`settings` 是
  `CUA_` / `CODEX_` / `SKY_CUA_` / `NODE_REPL_` 开头的环境变量（`CUA_DAEMON_IDLE` 除外）的 sha256，不一致回
  `settings`；`build` 是程序文件的路径、大小、mtime，不一致回 `stale` 并让旧进程退出，调用方等它走了再起新的。
  摘要只比对，不记录。
- **退出**：空闲 `CUA_DAEMON_IDLE` 秒（默认 600）、`--stop-daemon`、SIGTERM / SIGINT、程序文件变了。退出时走
  `server.shutdown()`，socket 文件删掉，服务随之退出。`--remove-agent` 先停它，免得留下一个连接已断的后台进程。
  同一状态目录靠 `daemon.lock` 的 `flock` 保证只有一个。
- **接受之后断了不重跑**：常驻进程回了 `accepted` 又在答复前消失，`daemon.call()` 抛 `Lost`，CLI 报错并提示先
  `get_app_state` 看一眼——动作可能已经执行。
- unix socket 路径上限 103 字节，状态目录太深时常驻进程起不来，CLI 自动留在一次性路径。

### 状态目录

- CLI 把截图落到 `<state>/screenshots`，只留最近 `screenshots_keep` 张（默认 50，`0` 不清理）。清理只认自己起的名字
  （`YYYYMMDD-HHMMSS-mmm-<tool>.<ext>`，`server._prune_screenshots()`；早先的版本没有毫秒段，同样认），用户放进去的
  其他文件不删；MCP 不落盘。文件名要到毫秒是因为经常驻进程一秒能跑好几次调用，只到秒时后一张会覆盖前一张。
- 常驻进程的 `daemon.sock` / `daemon.lock` / `daemon.log`（stderr，超过 256 KB 滚到 `.1`）也在这里。
- `audit.jsonl` 超过 `config.AUDIT_MAX_BYTES`（1 MB）滚到 `.1`，只留一代；轮转失败也照常追加。

### 运行时分发

- Sparkle feed `persistent.oaistatic.com/codex-app-prod/appcast.xml`，归档名 `ChatGPT-darwin-<arch>-<version>.zip`，
  内含 `ChatGPT.app`（bundle id 却是 `com.openai.codex`）。`sparkle:edSignature` 是对**归档字节**的 Ed25519 签名，
  用 app 内嵌 `SUPublicEDKey` 验证（LibreSSL 不含 Ed25519，`lib/vendor_fetch.py` 自带实现）。
- 易错点：官网的 `sidekick/public/ChatGPT.dmg` 是 **ChatGPT** 应用（`com.openai.chat`），不含 `cua_node`；feed 只发布 arm64。

## 5. 排障手册（按顺序试）

1. `--status`：`socketConnectable` / `bridge` / `appServerReachable` / `vendorDir` / `vendorHint`。
2. `--vendor`：用的哪份运行时、多份时是否选错；一份都没有 → `--fetch-vendor`。
3. `--preflight`：组件解析、服务进程、app-server 后端。
4. `<state>/appserver-shim.log`（只记方法名）确认服务真在用 shim；`CUA_SHIM_DEBUG=1` 看方法名与错误。
5. `CUA_APPSERVER=codex`：在 shim 与真实 CLI 间做 A/B。
6. `<state>/service.log`、`log show --last 5m --predicate 'process == "codex"'`（需非沙箱）。

## 6. 坑（都踩过，别再踩）

- **`CODEX_CLI_PATH` 会让 `node_repl` 用 `sandbox-exec` 隔离子内核**，宿主本身在 seatbelt 沙箱里时嵌套失败
  （`kernel exited (code=71)`）。`repl.build_env()` 默认剔除它、失败时回退最小 env。**不要加回来。**
- **PATH 只能经 LaunchAgent 的 `EnvironmentVariables` 传进服务**（`open --env`、`launchctl setenv` 都无效）。基础部分
  固定为 `guard.SERVICE_BASE_PATH`，**不要**改回拼接调用方的 PATH：否则 MCP 宿主和终端写出的 plist 不同，谁调用谁就
  重写 plist 并重启服务。
- **收到 SIGTERM / SIGINT 不能走正常的解释器退出**：stdin 读线程是 daemon、卡在 `readline()` 并持有缓冲锁，解释器
  收尾时拿不到锁就 abort（`Fatal Python error: _enter_buffered_busy`，macOS 弹"Python 意外退出"）。
  `server._terminate()` 先 `shutdown()` 再 `os._exit(128+signum)`；换成 `sys.exit()` 会原样复现。
- **不要对 extension host 的 socket 做 connect 试探**：host 只服务一个连接，断开即退出（试探后 JS 连接回
  `ECONNREFUSED`）。
- 服务没有客户端就退出、socket 消失（`ENOENT`）；守卫会 kickstart，`server.call()` 遇 transport 失败重建桥接并重试一次。
- **常规启动不要用 `kickstart -k`**：被节流推迟的那次启动刚拉起来就被 `-k` 杀掉（launchd 日志 `ran for 1ms`），
  于是再推迟一轮，节流要付两次——默认 10 秒间隔时，这就是连续 CLI 调用每次 15–21 秒的来源。`-k` 只留给
  `guard.ensure_socket()` 里"启动了但 `STARTUP_GRACE_S` 秒内 socket 不通"的重启。
- `-10005 codex app-server exited` 时 `ping` 仍成功，像"连上了但功能坏"；真实原因几乎总是 PATH 上没有可用的 `codex`。
- **Electron app 在后台时别信读回来的状态**：动作已经落地，截图和树却是旧的（§4"后台操作"）。看着没变就重发，
  结果是打两遍、点两次。先 `focus_app`，读到的状态和预期不符时隔一两秒再读，不要直接重试动作。
- **测试时别对没在运行的 app 调 `get_app_state`**：它会被启动并抢到前台，而且是用户默认配置的那个实例（测 VS Code 时
  就这样打开了用户自己的工作区）。要隔离实例就先自己起好（`open -g -n … --args --user-data-dir=…`），确认进程在了再读；
  VS Code 的 `--user-data-dir` 路径太长时它自己的 IPC socket 超限、起不来，用短路径。
- **只点刚读到的编号**：编号每次读都重排，凭上一棵树的印象去点，点到的可能是关闭按钮。
- 服务拒绝纯修饰键（`keyPressIncludedNoNonModifierKeys`）；键名按 xdotool（`Shift_L` 而非 `Shift`）。
- `frontmostApplicationChanged` 的触发条件没摸清：后台操作那轮测试一次都没遇到，所以它不是"目标 app 不在前台就报"
  （§4"后台操作"）。遇到了仍然是先 `focus_app` 再做。
- 截图是 JPEG，尽管 URL 带 `.png`；`server._sniff_mime()` 按魔数判定，别写死。
- `--call` 加 `2>&1` 会污染 JSON（服务日志走 stderr）；非交互 shell 里不给 `--json` 会一直等 stdin。
- **不要用未脱敏的 proxy 抓 app-server 流量**：早期这么干，把 `getAuthStatus` 的真实 JWT 写进了 `/tmp`。要取形状就用
  只输出 schema 的探针（字符串递归替换为 `<str:N>`，对 `authToken`/`token`/`eyJ…` 强制脱敏），用完立即覆写删除。
- **未经明确要求，不要探 Messages 类请求**：会读用户短信。

## 7. 扩展方式

- **加工具**：`server.py` 的 `TOOLS` 加 schema 并实现 `tool_<name>`；动作类用 `_action_tool()` 注册（自带 `observe`），
  走 `_action()`（自动开会话、审计、`observe` 回读），一次调用要发多个动作的照 `tool_type_text` 用 `_perform()` + `_acted()`。同步 `tests/smoke.py` 的 `EXPECTED_TOOLS`（要求完全一致）、SKILL.md 工具表、TOOLS.md。
- **加 shim 方法**：在 `lib/appserver_shim.py` 的 `HANDLERS` 注册，响应形状镜像真实服务（用 §6 的探针取），
  再用 `CUA_APPSERVER=codex` 做 A/B。
- **换协议版本**：只改 `config.API_VERSION`，重建后重跑两种运行形态的回归。
- **换运行时位置**：改 `config.vendor_search_paths()` 的顺序，用 `--vendor` 确认命中。
- **加内嵌模块**：加进 `tools/build-single-file.py` 的 `MODULES`，排在它导入的所有模块之后；要在包外直接执行的模块，
  导入按 `__package__` 分支。
- **加环境变量**：会改变一次调用结果的，名字用 `daemon.SETTINGS_PREFIXES` 里的前缀，否则常驻进程会拿着旧设置替新调用
  干活；只影响常驻进程自己的（如 `CUA_DAEMON_IDLE`）要像它一样从摘要里排除。
- **版本号**：只改 `config.VERSION`。`appserver_shim.py` 的 `USER_AGENT` / `CLIENT_VERSION` 是写死的，只影响
  `initialize` 上报的字符串，重新提取组件时顺手同步。
