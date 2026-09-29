# AGENTS.md — 维护者与 AI agent 须知

面向**改动本项目**的人或 agent；使用方看 [README.md](README.md)，技能使用者看
[SKILL.md](skill/codex-computer-use/SKILL.md)。本项目不重写引擎，只找对接缝：

```
宿主 → server.py（工具/策略/守卫）→ node_repl（签名跳板）→ unix socket → SkyComputerUseService
SkyComputerUseService → 从自身 PATH 解析 codex app-server → 命中本项目的 shim（取代 codex CLI）
```

## 1. 硬性不变量（改坏了就会静默失效）

| #  | 不变量                                                                                                                                      | 违反后果                                                 |
| -- | ------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------- |
| 1  | `config.API_VERSION == "CodexComputerUseIPC-5"` 是协议版本唯一真相源（`lib/repl.py` 用它填充 `lib/bridge.js` 的 `__API_VERSION__`） | `-10013 incompatibleClientVersion`，所有请求失败       |
| 2  | **必须**经 `node_repl` 连 socket；不要自签名、注入 entitlement 或改校验                                                             | 裸进程被`LOCAL_PEERTOKEN` + `SkyIPCRequirement` 拒掉 |
| 3  | 服务**必须**由 launchd（LaunchAgent）启动，不能作为普通子进程                                                                         | TCC 把权限归因到宿主 →`permissions are not granted`   |
| 4  | shim 默认`CUA_SHIM_AUTH=unauthenticated`，**不读** `~/.codex/auth.json`                                                           | 未经授权接触用户凭据                                     |
| 5  | 日志、踪迹、异常**不得**写入 token / 参数 / 结果                                                                                      | 凭据泄露（已发生过，见 §6）                             |
| 6  | `lib/*.py`、`lib/bridge.js`、`server.py` 中**不得出现 `'''`**，文件不得以反斜杠结尾                                           | 打包器用`r'''…'''` 内嵌源码，构建报错                 |
| 7  | `skill/codex-computer-use/bin/cua.py` 是**生成物**，不要手改                                                                        | 下次打包即被覆盖                                         |
| 7b | 只有这**一个**可运行产物；不要再引入 `bin/` 之类的第二套启动器                                                                      | 两种形态漂移，回归覆盖不到                               |
| 8  | 不得裁剪`vendor/macos/Codex Computer Use.app` 内任何文件                                                                                  | `CodeResources` 失效，Designated Requirement 破坏      |
| 9  | 不得绕过服务端的`forbidden` / `denied` 判定                                                                                             | 安全策略失效                                             |

## 2. 布局

```
server.py              MCP server + CLI 入口：工具、校验、动作映射、截图回传
lib/config.py          vendor 查找、极简 TOML、策略/状态文件
lib/guard.py           服务守卫：LaunchAgent、PATH 注入、-10005 自愈、vendor 安装、缺失提示
lib/repl.py            node_repl 客户端：启动、bridge 注入、env 净化与回退
lib/bridge.js          注入 JS 内核的 socket 桥（4B 帧 / JSON-RPC / 重连）
lib/policy.py          授权层：服务端策略 → 本地 allow/deny/ask → 审计
lib/mcp_stdio.py       最小 MCP stdio 传输（含服务端发起的 elicitation）
lib/appserver_shim.py  codex app-server 的最小替身
lib/vendor_fetch.py    运行时的下载、提取、拷贝与校验（Ed25519 + codesign + Team ID），guard 也复用它
tools/build-single-file.py  打包器：server.py + lib/ → 唯一产物
tools/fetch-vendor.py       vendor_fetch 的薄 CLI（默认写 <仓库>/vendor/macos）
tests/smoke.py         端到端冒烟测试（MCP + CLI 双路径）
skill/codex-computer-use/   技能包：bin/cua.py（产物）、SKILL.md、reference/
vendor/                提取出的运行时（gitignored）
LICENSE / SECURITY.md  MIT 许可 / 漏洞报告
```

## 3. 构建与测试

```bash
CUA="$PWD/skill/codex-computer-use/bin/cua.py"
python3 tools/build-single-file.py                                    # 改源码后重建产物
python3 tests/smoke.py --state com.apple.TextEdit --screenshots image # 单文件（交付形态）
python3 server.py --status                                            # 源码形态
"$CUA" --preflight && "$CUA" --status && "$CUA" --vendor              # 诊断三连
"$CUA" --unpack /tmp/up && diff -r lib /tmp/up/lib && diff -q server.py /tmp/up/server.py  # 须逐字节一致
```

换运行时版本：`python3 tools/fetch-vendor.py --latest --dest vendor/macos --force` → 跑冒烟 → 通过后把版本号
加进 `lib/vendor_fetch.py` 的 `VERIFIED_VERSIONS`。

- **必须在非沙箱 shell 里跑**：会写 `~/Library/LaunchAgents/`、`~/.config/` 并启动服务；沙箱里的
  `Operation not permitted` 是环境问题不是代码问题。
- smoke 断言"shim 踪迹必须增长"（必须由 shim 应答）；功能正常但此项失败，先查是否被切成了 `CUA_APPSERVER=codex`。
- smoke 用 `CUA_MCP_STATE_DIR` 把本机 LaunchAgent 的 PATH 指向 `<仓库>/.state/bin`；要恢复就用默认状态目录重跑
  `"$CUA" --install-agent`。

## 4. 已实测的架构事实（不必重新推导）

- **socket**：`~/Library/Group Containers/2DC432GLL2.com.openai.sky.CUAService/IPC/computeruse.sock`
  （`SKY_CUA_SERVICE_NATIVE_PIPE_PATH` 可覆盖），协议为 4 字节小端长度前缀 + JSON-RPC 2.0。
- **对端校验**：`LOCAL_PEERTOKEN` 取审计令牌，再按 `SkyIPCRequirement` 校验签名。`node_repl`（team
  `2DC432GLL2`，带 `application-groups`）满足；未签名进程连上即被断开。
- **接缝**：服务 spawn `<codex> app-server --listen stdio://`，`codex` 从**服务自己的 PATH** 解析
  （`CodexCLIExecutableLocator`）。
- **app-server 方法面封闭（5 个）**：`initialize`、`getAuthStatus`、`account/read`、`configRequirements/read`、
  `config/read`（外加 `initialized` 通知）。成功的 UI 动作也不引入新方法；服务会为不同阶段新起进程。
- Codex 主程序**不需要运行**；遗留的 `SkyComputerUseClient mcp` **无法**被外部复用。
- 拷贝的二进制与原件等价：签名、entitlement、Designated Requirement、TCC 授权全部保留。
- **动作载荷形状**：`ComputerUseIPCAppPerformActionRequest` 的 `action` 是 Swift 带关联值的枚举，按
  `{"<case>": {...}}` 编码，无标签关联值写成 `_0`（`{"type": {"_0": "…"}}`）。已实测：`paste` 为
  `{"paste": {"text": "…", "format": "text|md|html"}}`，两个字段都必填，`format` 只认这三个值（`md`/`html`
  会被渲染成富文本，`text` 原样插入）；它把文本写进剪贴板再按 ⌘V，失败时报
  `Timed out waiting for the application to read the clipboard`（目标元素没聚焦或不接受粘贴），结束后服务会还原
  用户剪贴板。
- **取任意类型字段形状的方法**（比猜 JSON 可靠）：解析服务二进制的 `__TEXT,__swift5_fieldmd` +
  `__swift5_reflstr` + `__swift5_typeref`。记录头 16 字节（`mangledTypeName`、`superclass`、`kind:u16`、
  `fieldRecordSize:u16`、`numFields:u32`），每个字段记录 12 字节，**字段名指针在 +8**（指向 reflstr，相对自身），
  类型指针在 +4。用 `xcrun swift-demangle` 解类型名。
- **官方分发源**：Sparkle feed `persistent.oaistatic.com/codex-app-prod/appcast.xml`，归档名
  `ChatGPT-darwin-<arch>-<version>.zip`，内含 `ChatGPT.app`（bundle id 却是 `com.openai.codex`）。
  `sparkle:edSignature` 是对**归档字节**的 Ed25519 签名，用 app 内嵌 `SUPublicEDKey` 验证（LibreSSL 不含
  Ed25519，故 `lib/vendor_fetch.py` 自带实现）。易错点：官网下载页的 `sidekick/public/ChatGPT.dmg` 是
  **ChatGPT** 应用（`com.openai.chat`），不含 `cua_node`；feed 目前只发布 arm64。

## 5. 排障手册（按顺序试）

1. `--status`：`socketConnectable` / `bridge` / `appServerReachable` / `vendorDir` / `vendorHint`。
2. `--vendor`：用的哪份运行时、多份时是否选错；一份都没有 → `--fetch-vendor`。
3. `--preflight`：组件解析、服务进程、app-server 后端。
4. `<state>/appserver-shim.log`（只记方法名）确认服务真在用 shim；`CUA_SHIM_DEBUG=1` 看方法名与错误。
5. `CUA_APPSERVER=codex`：在 shim 与真实 CLI 间做 A/B，定位是不是 shim 的问题。
6. `<state>/service.log`、`log show --last 5m --predicate 'process == "codex"'`（需非沙箱）。

## 6. 坑（都踩过，别再踩）

- **`CODEX_CLI_PATH` 会让 `node_repl` 用 `sandbox-exec` 隔离子内核**，宿主本身在 seatbelt 沙箱里时嵌套失败
  （`kernel exited (code=71)` + `sandbox_apply: Operation not permitted`）。`repl.build_env()` 默认剔除它、
  失败时回退最小 env。**不要加回来。**
- 只有 LaunchAgent 的 `EnvironmentVariables` 能把 PATH 传进服务；`open --env PATH=…`、`launchctl setenv PATH`
  都无效（已用记录 argv 的 shim 实测）。
- 服务空闲会自行退出、socket 消失（`ENOENT`）；守卫会 kickstart，`server.call()` 遇 transport 失败会重建桥接并重试一次。
- `-10005 codex app-server exited` 时 `ping` 仍成功，像"连上了但功能坏"；真实原因几乎总是 PATH 上没有可用的 `codex`。
- 服务拒绝纯修饰键（`keyPressIncludedNoNonModifierKeys`）、要求目标 app 在前台（`frontmostApplicationChanged`）；
  键名按 xdotool（`Shift_L` 而非 `Shift`）。
- 截图是 JPEG，尽管 URL 带 `.png`；`server._sniff_mime()` 按魔数判定，别写死。
- `--call` 加 `2>&1` 会污染 JSON（服务日志走 stderr）。
- **不要用未脱敏的 proxy 抓 app-server 流量**：早期这么干，把 `getAuthStatus` 的真实 JWT 写进了 `/tmp`。要取形状就用
  只输出 schema 的探针（字符串递归替换为 `<str:N>`，对 `authToken`/`token`/`eyJ…` 强制脱敏），用完立即覆写删除。

## 7. 扩展方式

- **加工具**：`server.py` 的 `TOOLS` 加 schema 并实现 `tool_<name>`；动作类走 `_action()`（负责审计、自动开会话、
  `app` 解析）。
- **加 shim 方法**：在 `lib/appserver_shim.py` 的 `HANDLERS` 注册，响应形状镜像真实服务（用 §6 末条的探针取），
  再用 `CUA_APPSERVER=codex` 做 A/B。
- **换协议版本**：只改 `config.API_VERSION`，重建后重跑两种运行形态的回归。
- **换运行时位置**：改 `config.vendor_search_paths()` 的顺序，用 `--vendor` 确认命中。
- **加内嵌模块**：加进 `tools/build-single-file.py` 的 `MODULES`，排在它导入的所有模块之后（产物的 `_MODULE_ORDER`
  由它生成）；要在包外直接执行的模块，导入按 `__package__` 分支。
- **版本号**：只改 `config.VERSION`，server、node_repl 握手、vendor_fetch 与产物头部都从它取。
- `appserver_shim.py` 的 `USER_AGENT` / `CLIENT_VERSION` 是写死的，只影响 `initialize` 上报的字符串；重新提取组件时
  顺手同步。
