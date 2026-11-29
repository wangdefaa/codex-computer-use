# AGENTS.md — 维护者与 AI agent 须知

面向**改动本项目**的人或 agent。使用看 [README.md](README.md)，原理看 [ARCHITECTURE.md](ARCHITECTURE.md)。
实测到的事实都在 [FINDINGS.md](FINDINGS.md)：服务的协议和行为、后台操作、浏览器扩展 host、授权、常驻进程、管理界面、
状态目录、运行时分发。**动哪一块之前先读对应小节**，别重新推导，也别凭印象改。

本项目不重写引擎，只找对接缝：

```
宿主 → server.py（工具/策略/守卫）→ node_repl（签名跳板）→ unix socket → SkyComputerUseService
SkyComputerUseService → 从自身 PATH 解析 codex app-server → 命中本项目的 shim（取代 codex CLI）
```

## 1. 硬性不变量

| #  | 不变量 | 违反后果 |
| -- | --- | --- |
| 1  | 协议版本只写在 `config.API_VERSION`（`CodexComputerUseIPC-5`），`repl.py` 用它填 `bridge.js`。Swift 引擎里是 `Config.apiVersion`，冒烟对照两者相等 | `-10013`，所有请求失败 |
| 2  | **必须**经 `node_repl` 连 socket；不自签名、不注入 entitlement、不改校验 | 裸进程被 `SkyIPCRequirement` 拒掉 |
| 3  | 服务**必须**由 launchd（LaunchAgent）启动，不能当普通子进程 | TCC 把权限记到宿主头上，`-10009` |
| 4  | 替身（`appserver_shim.py`）**不读** `~/.codex/auth.json`：`getAuthStatus` 回空 token，`account/read` 回没有账号。转交凭据的模式删了，别加回来 | 未经授权接触用户凭据 |
| 5  | 日志、踪迹、异常**不得**写入 token / 参数 / 结果 | 凭据泄露（发生过，见 §4） |
| 6  | 技能目录原样进签了名的 app 包，运行时**不得往里写东西**：三个入口都设 `sys.dont_write_bytecode`，目录里不留 `__pycache__` 和构建产物 | app 包签名失效 |
| 7  | 人和宿主用的引擎只有一份（`skill/codex-computer-use/engine/`），`bin/cua.py` 是固定入口，不加打包步骤。Swift 引擎（`app/Sources/CUAEngine`，命令 `cua`）在分阶段替它：替完之前 `cua` 命令不登记、不进 app 包、不写进 SKILL.md（库 `CUAEngine` 已编进 `CUAConsole`），两边都有的行为改一边就改另一边，`smoke.py --native` 守着 | 两份漂移；已登记的路径失效 |
| 8  | 不得修改、裁剪、重打包或重签名任何 OpenAI 组件 | 签名和 Designated Requirement 破坏 |
| 9  | 不得绕过服务端的 `forbidden` / `denied` | 安全策略失效 |
| 10 | 运行时（`~/.codex-computer-use/vendor/macos` 和 `macos.previous`）是 OpenAI 的专有二进制：不提交、不随仓库或 Release 发布、不进 `CUA Console.app`（`build-app.sh` 见到 Mach-O 就中止） | 构成再分发 |
| 11 | 下载的运行时**必须**过 Ed25519 验签：没有跳过的参数，发布源条目不带签名就拒绝 | 装上被篡改的二进制 |
| 12 | CUA Console（`app/`）是界面不是引擎：不连服务、不讲 MCP，不自己写策略、审批或运行时——策略、审批、状态和发布源列表在进程内走 `CUAEngine` 的 `Manage.run`（与 `cua --manage` 同路径），运行时替换走 `CUAEngine` 的 `Vendor.fetch` / `install` / `restore`；状态页三个服务按钮和「说明」页命令仍用内置的 `cua.py`。「说明」页只显示接入命令，不替用户登记。显示偏好存 `UserDefaults`，不进策略文件。画中画只读审计日志和屏幕：不向服务或引擎要事件，画面不落盘 | 两套校验漂移 |
| 13 | 对 `config.CONSOLE_BUNDLE_ID` 的拒绝写死在 `policy.authorize()` 里、排在本地 deny 之前，不可配置、不可审批 | agent 点管理界面给自己放行 |
| 14 | 授权弹窗谁来画都不动规则：`CUAConsole --approve` 只回一个答案；锁文件、超时、默认拒绝、审计、写名单、写 `approvals.json` 全在发问的引擎进程里（cua.py，或 Swift 的 `cua`）。没给出四种回答之一就回落到 `osascript`，不得当成允许 | 界面的毛病变成放行 |

## 2. 布局

```
skill/codex-computer-use/   技能包，也是整个引擎：原样可运行，原样进 app 包，没有构建步骤
  bin/cua.py                入口（二十来行）：把 engine/ 加进 sys.path；`app-server` 交给替身，其余交给 server.main()
  engine/server.py          MCP server + CLI：工具、校验、动作映射、截图回传、信号退出
  engine/lib/config.py      运行时位置、极简 TOML、策略/状态文件
  engine/lib/guard.py       服务守卫：LaunchAgent、PATH 注入、-10005 自愈、运行时安装、缺失提示
  engine/lib/repl.py        node_repl 客户端：启动、bridge 注入、env 净化与回退
  engine/lib/bridge.js      注入 JS 内核的 socket 桥（4B 帧 / JSON-RPC / 重连）
  engine/lib/browser.py     Chrome 扩展 host 直连客户端：标签页、正文、导航、点击、claim
  engine/lib/policy.py      授权层：服务端策略 → 本地 allow/deny/ask；浏览器按站点 read/write/deny
  engine/lib/dialog.py      ask 模式的审批弹窗（交给 CUA Console 画，回落到 osascript）与"弹窗中"锁文件
  engine/lib/mcp_stdio.py   最小 MCP stdio 传输
  engine/lib/daemon.py      CLI 常驻进程：socket 与对端 uid 校验、设置 / 构建摘要、一次一个请求、空闲退出
  engine/lib/appserver_shim.py  codex app-server 的最小替身
  engine/lib/vendor_fetch.py    运行时的下载、提取、拷贝与校验（Ed25519 + codesign + Team ID）
  SKILL.md、reference/      给 agent 的说明
tools/build-app.sh          构建管理界面：app/ + 技能目录 → app/build/CUA Console.app（临时签名）
app/Sources/CUAEngine/      Swift 引擎（库），按 engine/ 的模块分文件：Config、JSON（含 TOML）、Policy（策略 / 审批 / 锁 / 审计）、
                            Dialog（授权弹窗、改写策略文件）、Guard、AppServerShim、NodeRepl、StateText（树的整理、截图）、
                            Service、Tools（工具目录和动作）、MCP（stdio）、Daemon（常驻进程）、CommandLine、
                            Browser*（发现 / host 客户端 / 按站点授权 / 工具）、Vendor*（发布源 / 下载验签 / 换入 / 命令）、
                            Manage（`--manage` 和 `--remove-agent`）、PyJSON（按 CPython 的读法读写 JSON）、SelfTest*；
                            bridge.js、browser-host.js 是 engine/lib 里那两段 JS 的拷贝，编进二进制
app/Sources/cua/            命令 `cua`：一行 main；第一个参数是 `app-server` 时就是替身
app/                        CUA Console（SwiftUI，Swift 包）：链接 CUAEngine 进程内做管理操作和运行时替换，Engine 另调内置的
                            cua.py 跑状态页命令，Store 管状态，ApprovalPrompt 是授权弹窗，PictureInPicture 是画中画，其余是页面
tests/smoke.py              冒烟测试：离线部分（--offline），加上端到端的 MCP、一次性 CLI、经常驻进程的 CLI；--native 再拿 Swift 引擎对照
.github/workflows/          ci.yml（推送 / PR：语法、离线检查、构建 app、自检）、release.yml（v* 标签：打包发 Release）
ARCHITECTURE.md             原理与流程
FINDINGS.md                 实测记录：动手前查，测到新的往里记
LICENSE / SECURITY.md       MIT 许可 / 漏洞报告
```

## 3. 构建与测试

```bash
CUA="$PWD/skill/codex-computer-use/bin/cua.py"
python3 tests/smoke.py --offline                                      # 不需要服务和运行时的那部分（CI 跑的就是它）
python3 tests/smoke.py --state com.apple.TextEdit --screenshots image # 端到端
python3 tests/smoke.py --type com.apple.TextEdit                      # 加测 type_text（会往焦点元素里打字）
python3 tests/smoke.py --browser                                      # 加测浏览器（只读：状态和标签页；读写页面的实测见 FINDINGS）
python3 tests/smoke.py --console                                      # 加测管理界面（swift build + 自检）
tools/build-app.sh                                                    # 构建 CUA Console.app；--install 装到 ~/Applications
"$CUA" --preflight && "$CUA" --status && "$CUA" --vendor              # 诊断三连

swift build --package-path app -c release --product cua               # Swift 引擎
NAT="$(swift build --package-path app -c release --show-bin-path)/cua"
"$NAT" --selftest                                                     # 它自己的逻辑，不碰服务
python3 tests/smoke.py --offline --native "$NAT"                      # 和 Python 引擎逐项对照
python3 tests/smoke.py --state com.apple.TextEdit --native "$NAT"     # 再加经真实服务的对照
```

- **在非沙箱 shell 里跑**：会写 `~/Library/LaunchAgents/`、状态目录并启动服务；沙箱里的 `Operation not permitted` 是环境
  问题，不是代码问题。
- **没有构建步骤**：`bin/cua.py` 直接跑 `engine/` 里的源码。要测另一份拷贝（比如 app 包里那份），用 `CUA_MCP_LAUNCHER`
  指过去再跑 smoke。
- **跑端到端之前先 `"$CUA" --stop-daemon`**：默认状态目录的常驻进程还连着服务时，服务不会按 smoke 的状态目录重启，
  「shim 踪迹必须增长」这一项就失败（实测 `128 -> 128`，其余全过）。
- **跑完恢复 LaunchAgent**：smoke 把它指向 `<仓库>/.state/bin`。最后用默认状态目录跑一次
  `env -u CUA_MCP_STATE_DIR -u CUA_MCP_POLICY "$CUA" --install-agent`。
- `--type` 要目标 app 开着一个可丢弃的文稿、焦点在正文里。ABC 下跑一遍，再**手动**切到拼音跑一遍：程序切换输入源
  复现不出真实会话（FINDINGS「CUA 服务」）。
- 管理界面的无界面入口，都用 `CUA_MCP_STATE_DIR` 指到一个**临时**目录再跑：`CUAConsole --selftest`（保存 / 被拒 / 撤销 /
  并入名单，会写文件）、`--snapshot DIR [--light|--dark]`（每个页面和授权弹窗画成 PNG）、`--motion DIR`（侧边栏
  收起展开的抓帧）、`--icon DIR`（app 图标的 iconset）。
- 画中画的采集离屏验不了：`open -n -W -a "$PWD/app/build/CUA Console.app" --args --pip-probe DIR [BUNDLE-ID]` 报权限、
  帧数和小药丸数（FINDINGS「管理界面」）。每次构建后屏幕录制权限都要重新给，除非用 `CUA_SIGN_IDENTITY` 签——所以**先测再改**：
  有权限的那份构建还在时把要测的测完，并且别顺手 `--install`，那会把用户授过权的那份换掉。
- 授权弹窗的回归不弹真窗口：smoke 用一个假的 console 可执行文件测四种回答、乱答、崩溃、超时、锁、回落；
  Swift 引擎同样的回归在 `cua --selftest` 里（假 console 脚本，系统弹窗换成一个闭包）。
- 换运行时版本：`"$CUA" --fetch-vendor latest --force` → 冒烟 → 通过后把版本号加进 `vendor_fetch.VERIFIED_VERSIONS`
  （不行就 `--restore-vendor`）。
- **Swift 引擎做到哪了**：Python 引擎有的它都有——21 个工具、MCP stdio、`--call` 和常驻进程、`--manage`、运行时的
  下载 / 安装 / 恢复、`--install-agent` / `--remove-agent`、授权弹窗、`app-server`。`cua` 命令还没登记、没进 app 包
  （不变量 7）；库已编进 CUA Console。
- **`Guard.standIn`**：只有 `cua`（`CommandLineTool.run`）设它。没设的进程（CUA Console）不写 `<state>/bin/codex`、
  不装 LaunchAgent、不起服务，这些函数直接拒绝；别在别处设它。
- **两个引擎的常驻进程共用 socket 和协议**，互相当成别的构建：谁后 `--call`，谁把对方的请走再起自己的。
- **别用默认状态目录跑 `cua`**：谁跑过，`<state>/bin/codex` 就指向谁的替身。指到 `.build` 里的二进制，清一次构建服务就
  找不到 `codex`（`-10005`；Python 引擎下次起服务会改回来）。测试一律 `CUA_MCP_STATE_DIR` 加 `CUA_MCP_POLICY` 指临时目录，
  跑完同样要恢复 LaunchAgent。
- **CI**：`ci.yml`（推送 / PR）在 `macos-15` 上用 `/usr/bin/python3`（3.9，引擎支持的最低版本）做语法检查、跑
  `--offline`、构建 app、拿 Swift 引擎和 Python 引擎对照（`cua --selftest`、`--offline --native`）、跑自检、验签名；`release.yml` 在推 `v*` 标签时核对标签等于 `config.VERSION`，再把 app 的 zip
  发到 Release。两个文件**还没在 GitHub 上跑过**，只在本机用空的 `HOME` 和 3.9.6 演练过。服务、运行时、TCC 在 CI 上
  都没有，端到端只能在本机跑。

## 4. 坑（都踩过，别再踩）

- **`CODEX_CLI_PATH` 会让 `node_repl` 用 `sandbox-exec` 隔离子内核**，宿主本身在 seatbelt 沙箱里时嵌套失败
  （`kernel exited (code=71)`）。`repl.build_env()` 默认剔除它、失败时回退最小 env。**不要加回来。**
- **PATH 只能经 LaunchAgent 的 `EnvironmentVariables` 传进服务**（`open --env`、`launchctl setenv` 都无效）。基础部分
  固定为 `guard.SERVICE_BASE_PATH`，**不要**改回拼接调用方的 PATH：否则 MCP 宿主和终端写出的 plist 不同，谁调用谁就
  重写 plist 并重启服务。
- **收到 SIGTERM / SIGINT 不能走正常的解释器退出**：stdin 读线程是 daemon、卡在 `readline()` 并持有缓冲锁，解释器
  收尾时拿不到锁就 abort（`Fatal Python error: _enter_buffered_busy`，macOS 弹"Python 意外退出"）。
  `server._terminate()` 先 `shutdown()` 再 `os._exit(128+signum)`；换成 `sys.exit()` 会原样复现。
- **不要对 extension host 的 socket 做 connect 试探**：早先的 host 只服务一个连接，断开即退出（试探后 JS 连接回
  `ECONNREFUSED`）；26.1120 的不退了，但目录里还有别的运行时的 socket，照样不碰。
- 服务没有客户端就退出、socket 消失（`ENOENT`）；守卫会 kickstart，`server.request()` 遇 transport 失败重建桥接并重试一次。
  发给服务的请求都走它，**解析目标应用的那一个也是**：它是每个应用工具的第一个请求，绕过去的话，会话开着时服务没了
  （LaunchAgent 被卸、崩溃）就每次都报 `ECONNREFUSED`、一直不恢复（实测过，FINDINGS「Swift 引擎」）。
- **常规启动不要用 `kickstart -k`**：被节流推迟的那次启动刚拉起来就被 `-k` 杀掉（launchd 日志 `ran for 1ms`），
  于是再推迟一轮，节流要付两次——默认 10 秒间隔时，这就是连续 CLI 调用每次 15–21 秒的来源。`-k` 只留给
  `guard.ensure_socket()` 里"启动了但 `STARTUP_GRACE_S` 秒内 socket 不通"的重启。
- **kickstart 不保证起了服务**：launchd 还把 job 记作在运行时（上一个实例正要退出），plain kickstart 什么也不做，
  也不报错。`wait_for_socket(asked=True)` 会问 launchd 的 `state` 再要一次；别把这段当多余的删掉，也别把宽限后的
  `-k` 提前（见上一条）。经过在 FINDINGS「CUA 服务」。
- `-10005 codex app-server exited` 时 `ping` 仍成功，像"连上了但功能坏"；真实原因几乎总是 PATH 上没有可用的 `codex`。
- **Electron app 在后台时别信读回来的状态**：动作已经落地，截图和树却是旧的（FINDINGS「后台操作」）。看着没变就重发，
  结果是打两遍、点两次。先 `focus_app`，读到的状态和预期不符时隔一两秒再读，不要直接重试动作。
- **测试时别对没在运行的 app 调 `get_app_state`**：它会被启动并抢到前台，而且是用户默认配置的那个实例（测 VS Code 时
  就这样打开了用户自己的工作区）。要隔离实例就先自己起好（`open -g -n … --args --user-data-dir=…`），确认进程在了再读；
  VS Code 的 `--user-data-dir` 路径太长时它自己的 IPC socket 超限、起不来，用短路径。
- **只点刚读到的编号**：编号每次读都重排，凭上一棵树的印象去点，点到的可能是关闭按钮。
- 服务拒绝纯修饰键（`keyPressIncludedNoNonModifierKeys`）；键名按 xdotool（`Shift_L` 而非 `Shift`）。
- `frontmostApplicationChanged` 的触发条件没摸清：后台操作那轮测试一次都没遇到，所以它不是"目标 app 不在前台就报"
  （FINDINGS「后台操作」）。遇到了仍然是先 `focus_app` 再做。
- 截图是 JPEG，尽管 URL 带 `.png`；`server._sniff_mime()` 按魔数判定，别写死。
- **两个引擎写同一个 LaunchAgent，路径的写法要一字不差**：Swift 这边一开始用 `expandingTildeInPath`，把状态目录里的 `//`
  收成了 `/`，plist 就和 Python 写的差一个字节，谁运行谁重写、服务跟着重载。路径一律 `Config.join` / `Config.expandUser`，
  主目录先认 `$HOME`（`os.path.expanduser` 的规矩；`NSHomeDirectory()` 不认）。
- **往共用的日志里追加，要 `O_APPEND` 一次写完**：服务会同时起几个替身进程，`FileHandle` 先 seek 到末尾再写，踪迹里就丢行
  （实测六条丢一条）。审计日志同理，都走 `Files.append`。
- `--call` 加 `2>&1` 会污染 JSON（服务日志走 stderr）；非交互 shell 里不给 `--json` 会一直等 stdin。测试里起子进程
  同理：没东西可发就给 `stdin=DEVNULL`，别让它继承（`--debug-dump policy` 读到结尾才动，实测卡满 120 秒超时）。
- **不要用未脱敏的 proxy 抓 app-server 流量**：早期这么干，把 `getAuthStatus` 的真实 JWT 写进了 `/tmp`。要取形状就用
  只输出 schema 的探针（字符串递归替换为 `<str:N>`，对 `authToken`/`token`/`eyJ…` 强制脱敏），用完立即覆写删除。
- **未经明确要求，不要探 Messages 类请求**：会读用户短信。Calendar 类请求同理（读写用户的日历）。
- **探新运行时的状态形状时别把内容打出来**：读浏览器的 `skyshot` 会把用户正在看的页面带进输出。探针只打印键名和
  数量（`observedHostnames` 就是这样确认的），不打印树和域名。要看具体的值就别读用户的浏览器：另起一个空配置的实例
  放自己的测试页（`open -g -n -a "/Applications/Google Chrome.app" --args --user-data-dir=<临时目录> --no-first-run <网址…>`，
  本机 `/Applications` 和外置卷各有一个 Chrome，按 bundle id 会报 `Ambiguous`，传完整路径），策略用 `CUA_MCP_POLICY`
  指到一份只放行它的临时文件，测完按 pid 结束它。**`-g` 管不住 Chrome 抢前台**：两次全新启动里有一次直接到了前台，
  对已在运行的实例再 `open` 一个网址也会把它激活；所有网址在第一次启动时给全，切标签用服务的 `press_key`。
- **判站点不用 `urlsplit` / `URLComponents`**：它们和 Chromium 的读法不一样，`https://bank.example\@x.example/` 就是这样
  绕过名单的。两边都走手写的 `config.url_host` / `Authorization.urlHost`，拿不准的回 `""`；名单条目走同一套，读不懂的
  整份策略拒用（FINDINGS「浏览器扩展 host」）。
- **Swift 里比对来自 URL、策略文件、工具参数的文字，用 `PythonText` 按标量比**：`String` 的 `==` / `hasPrefix` 按字素和
  规范等价算（`é` 等于 `e` 加组合符；前缀后面紧跟组合符就不成立），`lowercased()` 对希腊词尾 σ 和 Python 不一样；
  `JSONSerialization` 还会吃掉每个字符串开头的 U+FEFF，所以 `JSON.parse` 走 `Py.loads`，别换回去。
- **画中画的采集别写回「显示器 + 只包含目标应用」**：系统会给那个应用的每个窗口加共享小药丸，盖住关闭 / 最小化 / 全屏，
  这三个按钮也从服务读到的树里消失，agent 就点不到了。现在是「显示器，排除其余应用」（`CapturePlan.Style.display`），
  旧的留在 `--pip-probe … --style=apps` 里做对照。
- **CUA Console 里要把别的应用带到前台，别用 `NSRunningApplication.activate()`**：它开着窗口（有程序坞图标）又不在前台时
  返回 `false`、什么也不动，从终端起的小程序还复现不出来。走 `NSWorkspace.openApplication`（`PiP.bringForward`）。
- **状态目录别放太深**：`<state>/daemon.sock` 超过 103 字节就没有常驻进程，`--call` 悄悄变成一次性的，服务每次调用完
  就退出（它画的光标也跟着没了）。要服务留着，用一个开着的 MCP 会话。
- **测试不真跑会动用户环境的命令**：`--remove-agent`（label 是全局的，换了 HOME 卸的也是用户那个）、对真实目录的
  `--fetch-vendor` / `--install-vendor` / `--restore-vendor`、连真实扩展 host 的 `browser_*`。对照只比「会做什么」
  （`--debug-dump`）和临时目录里的结果；`vendor-*` 的 dump 只肯写临时目录。

## 5. 排障（按顺序试）

1. `--status`：`socketConnectable` / `bridge` / `appServerReachable` / `vendorDir` / `vendorHint`。
2. `--vendor`：运行时在不在、能不能用；没有就 `--fetch-vendor`。
3. `--preflight`：组件、服务、签名连接、app-server 逐项检查，查完不留服务。
4. `<state>/appserver-shim.log`（只记方法名）确认服务找到的 `codex` 是本项目的替身；`CUA_SHIM_DEBUG=1` 看方法名与错误。
5. `<state>/service.log`、`log show --last 5m --predicate 'process == "codex"'`（需非沙箱）。

## 6. 扩展方式

- **加工具**：`engine/server.py` 的 `TOOLS` 加 schema 并实现 `tool_<name>`；动作类用 `_action_tool()` 注册（自带 `observe`），
  走 `_action()`（自动开会话、审计、`observe` 回读），一次调用要发多个动作的照 `tool_type_text` 用 `_perform()` + `_acted()`。同步 `tests/smoke.py` 的 `EXPECTED_TOOLS`（要求完全一致）和 SKILL.md 的工具表。Swift 引擎也要有的，加进 `Catalogue.tools` 和
  `Service.handlers`，冒烟的 `_native_scenarios` 加一例。
- **加替身的方法**：在 `engine/lib/appserver_shim.py` 的 `HANDLERS` 注册，响应形状镜像真实的 `codex app-server`
  （用 §4 的探针对着真实的 CLI 取）。切到真实 CLI 做对照的开关（`CUA_APPSERVER=codex`）已删。
- **换协议版本**：改 `config.API_VERSION` 和 `Config.apiVersion`，重跑冒烟。
- **改两个引擎都有的东西**（策略字段、授权顺序和拒绝的措辞、LaunchAgent、替身的方法、树的整理、`bridge.js`、
  工具的 schema 和动作、弹窗的文案和协议、策略文件的改写、常驻进程的协议、MCP 的应答）：Python 和 `CUAEngine` 里对应的
  文件一起改，`bridge.js` 改完拷过去，冒烟的 `NATIVE_*` 表或 `_native_scenarios` 里加一例。现在没有只在一边的行为：改一边就改另一边。
- **加引擎模块**：放进 `engine/lib/`，用相对导入（`from . import config`）；`daemon.build()` 会自动把它算进
  构建摘要。要当脚本直接执行的模块（只有替身是这样），照它在 `__main__` 里补 `sys.path` 并关掉字节码。
- **加环境变量**：会改变一次调用结果的，名字用 `daemon.SETTINGS_PREFIXES`（Swift：`Daemon.settingsPrefixes`）里的前缀，否则常驻进程会拿着旧设置替新调用
  干活；只影响常驻进程自己的（如 `CUA_DAEMON_IDLE`）要像它一样从摘要里排除。
- **加策略字段**：`config.DEFAULT_POLICY` 加默认值、`policy_from()` 加校验；需要严格拒绝错误形状的再加进
  `write_policy()`。要在管理界面里可编辑，`PolicyDraft` 的 `init(policy:)` 和 `merged(into:)` 两处都要加，再加到页面上。
- **加 `--manage` 操作**：`server.MANAGE_OPS` 和 `_MANAGE` 各加一项；写操作必须先校验、原子写入、记审计。
- **加管理界面的页面**：`Page` 枚举加一项（标题、线条图标）并放进 `Page.groups`，`PageView` 的 `switch` 加一支，
  页面用 `SettingsPage(.xxx) { … }` 包起来（不整页滚动的用 `.pageColumn(fillsHeight: true)`，别自己写边距和宽度）；`Headless.runSnapshot()` 会自动画它，比窗口长的页面再加进 `-full` 那一组。
- **加设置项**：会影响 Computer Use 能做什么的是策略字段，走上面"加策略字段"，控件放进 `PreferencesView` 并绑
  `store.draft`；只管这个 app 怎么显示的是偏好：`Preferences` 里加键，页面上用
  `@AppStorage(键, store: Preferences.store)`（离屏出图时 `store` 换成一个空的 suite，所以别直接写
  `UserDefaults.standard`）。
- **改授权弹窗**：窗口在 `ApprovalPrompt.swift`，协议变了就把 `dialog.PROMPT_PROTOCOL`、`Dialog.promptProtocol` 和
  `Info.plist` 的 `CUAApprovalPrompt` 一起加一；风险提示的名单在 `Models.swift` 的 `RiskHint`，只是文案，不参与判定。
- **版本号**：改 `config.VERSION` 和 `Config.version`。`appserver_shim.py` 的 `USER_AGENT` / `CLIENT_VERSION` 是写死的，只影响
  `initialize` 上报的字符串，重新提取组件时顺手同步。
