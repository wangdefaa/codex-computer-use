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
lib/appserver_shim.py  codex app-server 的最小替身
lib/vendor_fetch.py    运行时的下载、提取、拷贝与校验（Ed25519 + codesign + Team ID）
tools/build-single-file.py  打包器：server.py + lib/ → 唯一产物
tools/fetch-vendor.py       vendor_fetch 的薄 CLI（默认写 <仓库>/vendor/macos）
tests/smoke.py         端到端冒烟测试（MCP + CLI 双路径）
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
python3 tests/smoke.py --browser                                      # 加测浏览器（需扩展已连接）
"$CUA" --preflight && "$CUA" --status && "$CUA" --vendor              # 诊断三连
"$CUA" --unpack /tmp/up && diff -r lib /tmp/up/lib && diff -q server.py /tmp/up/server.py  # 须逐字节一致
```

- **必须在非沙箱 shell 里跑**：会写 `~/Library/LaunchAgents/`、`~/.config/` 并启动服务；沙箱里的
  `Operation not permitted` 是环境问题不是代码问题。
- 源码形态回归：用 `CUA_MCP_LAUNCHER` 指向一个 `exec python3 server.py "$@"` 的包装脚本再跑 smoke。
- smoke 断言"shim 踪迹必须增长"；功能正常但此项失败，先查是否被切成了 `CUA_APPSERVER=codex`。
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
- **动作载荷**：`ComputerUseIPCAppPerformActionRequest` 的 `action` 是 Swift 带关联值的枚举，按
  `{"<case>": {...}}` 编码，无标签关联值写成 `_0`（`{"type": {"_0": "…"}}`）。`paste` 为
  `{"paste": {"text": "…", "format": "text|md|html"}}`，两个字段都必填；失败时报
  `Timed out waiting for the application to read the clipboard`（目标没聚焦或不接受粘贴），结束后服务还原剪贴板。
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
- 服务空闲会自行退出、socket 消失（`ENOENT`）；守卫会 kickstart，`server.call()` 遇 transport 失败重建桥接并重试一次。
- `-10005 codex app-server exited` 时 `ping` 仍成功，像"连上了但功能坏"；真实原因几乎总是 PATH 上没有可用的 `codex`。
- 服务拒绝纯修饰键（`keyPressIncludedNoNonModifierKeys`）、要求目标 app 在前台（`frontmostApplicationChanged`）；
  键名按 xdotool（`Shift_L` 而非 `Shift`）。
- 截图是 JPEG，尽管 URL 带 `.png`；`server._sniff_mime()` 按魔数判定，别写死。
- `--call` 加 `2>&1` 会污染 JSON（服务日志走 stderr）；非交互 shell 里不给 `--json` 会一直等 stdin。
- **不要用未脱敏的 proxy 抓 app-server 流量**：早期这么干，把 `getAuthStatus` 的真实 JWT 写进了 `/tmp`。要取形状就用
  只输出 schema 的探针（字符串递归替换为 `<str:N>`，对 `authToken`/`token`/`eyJ…` 强制脱敏），用完立即覆写删除。
- **未经明确要求，不要探 Messages 类请求**：会读用户短信。

## 7. 扩展方式

- **加工具**：`server.py` 的 `TOOLS` 加 schema 并实现 `tool_<name>`；动作类走 `_action()`（审计、自动开会话、
  `app` 解析）。同步 `tests/smoke.py` 的 `EXPECTED_TOOLS`（要求完全一致）、SKILL.md 工具表、TOOLS.md。
- **加 shim 方法**：在 `lib/appserver_shim.py` 的 `HANDLERS` 注册，响应形状镜像真实服务（用 §6 的探针取），
  再用 `CUA_APPSERVER=codex` 做 A/B。
- **换协议版本**：只改 `config.API_VERSION`，重建后重跑两种运行形态的回归。
- **换运行时位置**：改 `config.vendor_search_paths()` 的顺序，用 `--vendor` 确认命中。
- **加内嵌模块**：加进 `tools/build-single-file.py` 的 `MODULES`，排在它导入的所有模块之后；要在包外直接执行的模块，
  导入按 `__package__` 分支。
- **版本号**：只改 `config.VERSION`。`appserver_shim.py` 的 `USER_AGENT` / `CLIENT_VERSION` 是写死的，只影响
  `initialize` 上报的字符串，重新提取组件时顺手同步。
