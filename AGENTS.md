# AGENTS.md — 维护者与 AI agent 须知

面向**改动本项目**的人或 agent。使用看 [README.md](README.md)，原理看 [ARCHITECTURE.md](ARCHITECTURE.md)。
实测到的事实都在 [FINDINGS.md](FINDINGS.md)：服务的协议和行为、后台操作、浏览器扩展 host、授权、常驻进程、管理界面、
状态目录、运行时分发、Swift 引擎、HTTP 传输。**动哪一块之前先读对应小节**，别重新推导，也别凭印象改。

本项目不重写服务，只找对接缝：

```
宿主 → cua（工具/策略/守卫）→ node_repl（签名跳板）→ unix socket → SkyComputerUseService
SkyComputerUseService → 从自身 PATH 解析 codex app-server → 命中 `cua app-server`（取代 codex CLI）
```

## 1. 硬性不变量

| #  | 不变量 | 违反后果 |
| -- | --- | --- |
| 1  | 协议版本只写在 `Config.apiVersion`（`CodexComputerUseIPC-5`），`NodeRepl` 用它填 `bridge.js` | `-10013`，所有请求失败 |
| 2  | **必须**经 `node_repl` 连 socket；不自签名、不注入 entitlement、不改校验 | 裸进程被 `SkyIPCRequirement` 拒掉 |
| 3  | 服务**必须**由 launchd（LaunchAgent）启动，不能当普通子进程 | TCC 把权限记到宿主头上，`-10009` |
| 4  | 替身（`AppServerShim`）**不读** `~/.codex/auth.json`：`getAuthStatus` 回空 token，`account/read` 回没有账号。转交凭据的模式删了，别加回来 | 未经授权接触用户凭据 |
| 5  | 日志、踪迹、异常**不得**写入 token / 参数 / 结果 | 凭据泄露（发生过，见 §4） |
| 6  | 技能目录（`skill/codex-computer-use/`）只有文本：`bin/cua` 启动脚本、`SKILL.md`、`reference/`。原样进签了名的 app 包，运行时**不得往里写东西**，不放二进制和构建产物（`build-app.sh` 见到 Mach-O 就中止） | app 包签名失效；目录没法当文本同步 |
| 7  | 引擎只有一份：库 `app/Sources/CUAEngine`，命令 `cua`，装在 `CUA Console.app/Contents/MacOS/`。`bin/cua` 只找到它再 `exec`，不带逻辑。Python 引擎删了，它当时的回答在 `tests/reference/`：行为变了回放就红，有意的改动读过差异再 `--bless` | 两份漂移；没人发现的行为变化 |
| 8  | 不得修改、裁剪、重打包或重签名任何 OpenAI 组件 | 签名和 Designated Requirement 破坏 |
| 9  | 不得绕过服务端的 `forbidden` / `denied` | 安全策略失效 |
| 10 | 运行时（`~/.codex-computer-use/vendor/macos` 和 `macos.previous`）是 OpenAI 的专有二进制：不提交、不随仓库或 Release 发布、不进 `CUA Console.app`（包里的二进制只有本项目构建的 `CUAConsole` 和 `cua`） | 构成再分发 |
| 11 | 下载的运行时**必须**过 Ed25519 验签：没有跳过的参数，发布源条目不带签名就拒绝 | 装上被篡改的二进制 |
| 12 | CUA Console（`app/Sources/CUAConsole`）是界面不是引擎：不连服务、不讲 MCP，不自己写策略、审批或运行时——这些在进程内走 `CUAEngine` 的 `Manage.run`、`Vendor.fetch` / `install` / `restore`、`HTTP.status`；要装 LaunchAgent、起服务的（状态页的服务按钮、「HTTP」页的开关）交给包里的 `cua`。`Guard.standIn` 只有 `cua` 设，没设的进程不写 `<state>/bin/codex`、不装 agent。「说明」页只显示接入命令，不替用户登记。显示偏好存 `UserDefaults`，不进策略文件。画中画只读审计日志和屏幕：不向服务或引擎要事件，画面不落盘。权限标识同样只读：本 app 的屏幕录制问系统，服务的两项从审计日志推断；授权浮窗只打开系统设置、给出可拖的应用文件，不替用户授权 | 两套校验漂移 |
| 13 | 对 `Config.consoleBundleID` 的拒绝写死在授权里、排在本地 deny 之前，不可配置、不可审批 | agent 点管理界面给自己放行 |
| 14 | 授权弹窗谁来画都不动规则：`CUAConsole --approve` 只回一个答案；锁文件、超时、默认拒绝、审计、写名单、写 `approvals.json` 全在发问的那个 `cua` 进程里。没给出四种回答之一就回落到 `osascript`，不得当成允许 | 界面的毛病变成放行 |
| 15 | HTTP 传输（`cua --http`）默认关，默认只绑 IPv4 的 `127.0.0.1`。别的地址只在用户自己给出时才绑（`--bind` / `CUA_HTTP_BIND` / 管理界面；IPv4 字面量，`0.0.0.0` 是全部），从不绑 IPv6，agent 和测试不替用户改。每个请求：`Host` 恰好是「这条连接落在的地址:<端口>」（数字对数字，不认 `localhost` 和任何域名）、没有 `Origin`、带对的令牌，按 `HTTP.inspectHead` 的顺序判，不回 `Access-Control-*`。令牌只在 `<state>/http-token`（0600），不进 plist、参数、环境、日志、审计、任何输出；用户自定的从标准输入进来（`--set-http-token`），16–256 个字符。和 stdio 同一份分发，策略、弹窗、审计都在这个进程里；请求里的东西不进日志，被拒的只记计数 | 网页或别的进程能驱动这台 Mac；令牌泄露 |
| 16 | agent 的宿主永不驱动：`Hosts.known`（专门跑 agent 的应用和终端）对谁都拒；调用方父进程链经过的每一层应用包对这个调用方拒。链：stdio 和一次性调用是本进程的，常驻进程按每个请求的 `LOCAL_PEERPID` 取调用方的，HTTP 没有链。链走不到 launchd（有进程查不到、成环）算「未知」，未知时所有应用都拒、常驻进程不接这个请求，**不能当成没有宿主**。只比标识和路径，不比名字；服务没给这两样的目标，调用方有宿主时也拒。写死在授权里，排在管理界面之后、本地 deny 之前，不可配置、不可审批、不弹窗；名单只增不减 | agent 点自己宿主里的授权框给自己放行 |

## 2. 布局

```
app/                        Swift 包，三个产物：
  Sources/CUAEngine/        引擎（库）：Config、JSON（含 TOML）、PyJSON（按 CPython 的读法读写 JSON）、Policy（策略 / 审批 /
                            锁 / 审计）、Dialog（授权弹窗、改写策略文件）、Guard（LaunchAgent、PATH 注入、-10005 自愈）、
                            AppServerShim、NodeRepl、StateText（树的整理和按词筛选、截图）、Hints（失败提示）、Hosts（agent 的宿主：
                            名单和父进程链）、Service、Tools（工具目录和动作）、
                            MCP（分发、stdio）、HTTP / HTTPServer（HTTP 传输：令牌、agent、请求校验、监听）、Daemon（CLI
                            常驻进程）、CommandLine、Browser*（发现 / host 客户端 / 按站点授权 / 工具）、Vendor*（发布源 /
                            下载验签 / 换入 / 命令）、Manage（`--manage`、`--remove-agent`）、SelfTest*；
                            bridge.js、browser-host.js 编进二进制
  Sources/cua/              命令 `cua`：一行 main；第一个参数是 `app-server` 时就是替身
  Sources/CUAConsole/       管理界面（SwiftUI）：Engine（找包里的 `cua`、进程内的管理操作）、Store（状态）、
                            ApprovalPrompt（授权弹窗）、PictureInPicture（画中画）、GrantHelper（系统设置旁的授权浮窗）、
                            Headless（自检和离屏出图），其余是页面
skill/codex-computer-use/   给 agent 的技能目录，只有文本
  bin/cua                   启动脚本（sh）：$CUA_BIN → 所在的 app 包 → ~/Applications → /Applications，然后 exec
  SKILL.md、reference/      给 agent 的说明
tools/build-app.sh          构建 app/build/CUA Console.app：两个二进制 + 技能目录，临时签名
tools/install.sh            终端安装（sh）：从 Release 下载、对 SHA-256、整份替换；README 那条 curl 跑的就是它
tests/smoke.py              冒烟测试：离线部分（--offline：回放、启动脚本、安装脚本、HTTP），加上经真实服务的 MCP、命令行、常驻进程
tests/reference/            Python 引擎当时的回答，回放的基准（22 个 JSON）
tests/http_transport.py     HTTP 传输经真实套接字的测试
.github/workflows/          ci.yml（推送 / PR）、release.yml（v* 标签：发 CUA-Console.zip、校验和、install.sh）
ARCHITECTURE.md             原理与流程
FINDINGS.md                 实测记录：动手前查，测到新的往里记
LICENSE / SECURITY.md       MIT 许可 / 漏洞报告和 HTTP 传输防不住的事
```

## 3. 构建与测试

```bash
swift build --package-path app -c release                              # cua 和 CUAConsole
CUA="$(swift build --package-path app -c release --show-bin-path)/cua"
S="$(mktemp -d)"                                                       # 测试一律用临时状态目录
CUA_MCP_STATE_DIR="$S" CUA_MCP_POLICY="$S/policy.json" "$CUA" --selftest   # 引擎自己的逻辑，不碰服务
python3 tests/smoke.py --offline --cua "$CUA"                          # 回放 + 启动脚本 + 安装脚本 + HTTP（CI 跑的就是这些）
python3 tests/http_transport.py "$CUA"                                 # 只跑 HTTP 那部分；加 --wide 才在 0.0.0.0 和本机网卡地址上各听几秒
python3 tests/smoke.py --state com.apple.TextEdit --screenshots image --cua "$CUA"   # 端到端
python3 tests/smoke.py --type com.apple.TextEdit --cua "$CUA"          # 加测 type_text（会往焦点元素里打字）
python3 tests/smoke.py --browser --cua "$CUA"                          # 加测浏览器（只读：状态和标签页）
python3 tests/smoke.py --console                                       # 加测管理界面（swift build + 自检）
tools/build-app.sh                                                     # 构建 CUA Console.app；--install 装到 ~/Applications
APP="$HOME/Applications/CUA Console.app/Contents/MacOS/cua"            # 装好的那份
"$APP" --preflight && "$APP" --status && "$APP" --vendor               # 诊断三连
```

- **在非沙箱 shell 里跑**：会写 `~/Library/LaunchAgents/`、状态目录并启动服务；沙箱里的 `Operation not permitted` 是环境
  问题，不是代码问题。
- **回放**：`--offline` 拿 `cua` 的回答（多数经 `cua --debug-dump NAME`）和 `tests/reference/` 比。记录里跟这次运行有关的
  东西是占位符（临时目录、主目录、主机名、端口、时钟、本机装没装 Codex），见 `smoke.py` 的 `PLACEHOLDER_SPECS`；时区固定成
  录制时的（`REFERENCE_ZONE`，没写时区的日期两个引擎都按本地时间算）。有意改了行为：
  先看失败行里的差异，再 `--offline --bless`，它只改 `tests/reference/` 并逐项打印 `BLESSED`；提交时说明每一项为什么变。
  没有 `--record` 了，记录是 3.9 下录的（3.13 起 `json` 的报错措辞变了，3.14 的 base64 更严，Swift 引擎照的是 3.9）。
- `--cua` 不给时用 `$CUA_BIN`，再没有就用 release 构建目录里的。给 app 包里的那份也行（`…/CUA Console.app/Contents/MacOS/cua`）。
- **别用默认状态目录跑构建目录里的 `cua`**：谁跑过，`<state>/bin/codex` 和 LaunchAgent 就指向谁。指到 `.build` 里的二进制，
  清一次构建服务就找不到 `codex`（`-10005`）。测试一律 `CUA_MCP_STATE_DIR` 加 `CUA_MCP_POLICY` 指临时目录。
- **跑端到端之前先 `"$APP" --stop-daemon`**：默认状态目录的常驻进程还连着服务时，服务不会按 smoke 的状态目录重启，
  「替身踪迹必须增长」这一项就失败。
- **跑完恢复 LaunchAgent**：smoke（非离线）把它指向测试的状态目录。最后用装好的那份、默认状态目录跑一次
  `env -u CUA_MCP_STATE_DIR -u CUA_MCP_POLICY "$APP" --install-agent`。
- `--type` 要目标 app 开着一个可丢弃的文稿、焦点在正文里。ABC 下跑一遍，再**手动**切到拼音跑一遍：程序切换输入源
  复现不出真实会话（FINDINGS「CUA 服务」）。
- 管理界面的无界面入口，都用 `CUA_MCP_STATE_DIR` 指到一个**临时**目录再跑：`CUAConsole --selftest`（保存 / 被拒 / 撤销 /
  并入名单，会写文件；HTTP 开关只对着一个假引擎脚本测）、`--snapshot DIR [--light|--dark]`（每个页面和授权弹窗画成 PNG，
  HTTP 面板用的是编出来的「已开、在运行」）、`--motion DIR`（侧边栏收起展开的抓帧）、`--icon DIR`（app 图标的 iconset）。
  `--http-command URL TOKEN-FILE` 只打印「说明」页那条登记命令，什么都不读，用来黑盒测引号。
  `--motion DIR` 现在还抓翻页、保存条升起、保存后收起（会真存一次策略，所以同样指到临时目录）；再到设置页上收起展开
  侧边栏、切深浅色，各量一个数：那个分段控件偏出原位多少（该是 0）、盖上去的旧画面和窗口差多少（该是 0%）、整窗亮度
  是不是逐帧过去的。量出毛病打印 `WRONG:`，以状态 1 退出。
- 画中画的面板和阴影不用权限就能看：`CUAConsole --pip-look DIR` 把真面板显示约两秒（画面是自己画的），把自己这两个
  窗口读回来写成 `look.png`，`look.json` 里是两个窗口的位置、层次和阴影几处的深浅。
- 画中画的采集离屏验不了：`open -n -W -a "$PWD/app/build/CUA Console.app" --args --pip-probe DIR [BUNDLE-ID]` 报权限、
  帧数和小药丸数（FINDINGS「管理界面」）。每次构建后屏幕录制权限都要重新给（临时签名跟着二进制变）——所以**先测再改**：
  有权限的那份构建还在时把要测的测完，并且别顺手 `--install`，那会把用户授过权的那份换掉。
- 安装脚本只对着临时目录里摆成 Release 样子的文件测（`CUA_INSTALL_FROM=file://…`），目的地一律用 `CUA_INSTALL_DIR` 给，
  `HOME` 里放一份假的 app（脚本万一不认目的地，落到的是它）。要看「没给时装到哪」，只用那份必被拒的发布（校验和不对、
  包里也没有 app），`PATH` 前面再垫一层会失败的 `mv` / `cp` / `ditto` / `mkdir`，读报错里的路径。
- 授权弹窗的回归不弹真窗口：`cua --selftest` 用一个假的 console 脚本测四种回答、乱答、崩溃、超时、锁、回落，系统弹窗
  换成一个闭包。
- **HTTP 测试只听 `127.0.0.1`**：听到外面的那几项要 `--wide` 才跑（随机令牌、空策略、几秒），系统防火墙开着时自动跳过，
  不然会弹系统的对话框。`--set-http-token` / `--new-http-token` 在换过的 `HOME` 里可以真跑：那里没有 plist，就不会去问 launchd。
- **HTTP 的 agent 不在测试里真装**：`--install-http` / `--remove-http` 的 label 是全局的。逻辑走接缝（`HTTP.runLaunchctl`）
  和 `--debug-dump http-agent-plist`；请求怎么判用 `--debug-dump http-decide`（纯函数，不开套接字）。真装真卸只在本机手动做。
- 换运行时版本：`"$APP" --fetch-vendor latest --force` → 冒烟 → 通过后把版本号加进 `Vendor.verifiedVersions`
  （不行就 `--restore-vendor`）。
- **CI**：`ci.yml`（推到 main / PR）在 `xcode-27` 镜像上用 Xcode 27.0 构建 app（`DEVELOPER_DIR` 写死，和本机同一个版本：
  更旧的编不过，更新的 SDK 下窗口什么样没人看过；本机换 Xcode 时两个工作流跟着改），用包里的那份 `cua` 跑 `--selftest` 和 `/usr/bin/python3`（3.9，测试
  支持的最低版本）下的 `smoke.py --offline`，再跑界面自检、验签名；`release.yml` 在推 `v*` 标签时核对标签等于 `Config.version`、
  `install.sh` 指的是本仓库，拿打好的 zip 走一遍安装脚本，再把 zip、校验和、`install.sh` 发到 Release（文件名固定，
  `releases/latest/download/` 才取得到）。`ci.yml` 在 GitHub 上跑通过（2026-11-30），`release.yml` **还没跑过**。服务、运行时、TCC 在
  CI 上都没有，端到端只能在本机跑。

## 4. 坑（都踩过，别再踩）

- **`CODEX_CLI_PATH` 会让 `node_repl` 用 `sandbox-exec` 隔离子内核**，宿主本身在 seatbelt 沙箱里时嵌套失败
  （`kernel exited (code=71)`）。`NodeRepl.environment()` 默认剔除它、失败时回退最小 env。**不要加回来。**
- **PATH 只能经 LaunchAgent 的 `EnvironmentVariables` 传进服务**（`open --env`、`launchctl setenv` 都无效）。基础部分
  固定为 `Guard.serviceBasePath`，**不要**改回拼接调用方的 PATH：否则 MCP 宿主和终端写出的 plist 不同，谁调用谁就
  重写 plist 并重启服务。
- **LaunchAgent 里的路径，写法要一字不差**：`expandingTildeInPath` 会把状态目录里的 `//` 收成 `/`，plist 差一个字节，
  不同来路的调用就互相重写、服务跟着重载。路径一律 `Config.join` / `Config.expandUser`，主目录先认 `$HOME`
  （`NSHomeDirectory()` 不认）。
- 服务没有客户端就退出、socket 消失（`ENOENT`）；守卫会 kickstart，`Service.request()` 遇 transport 失败重建桥接并重试一次。
  发给服务的请求都走它，**解析目标应用的那一个也是**：它是每个应用工具的第一个请求，绕过去的话，会话开着时服务没了
  （LaunchAgent 被卸、崩溃）就每次都报 `ECONNREFUSED`、一直不恢复（实测过，FINDINGS「Swift 引擎」）。
- **常规启动不要用 `kickstart -k`**：被节流推迟的那次启动刚拉起来就被 `-k` 杀掉（launchd 日志 `ran for 1ms`），
  于是再推迟一轮，节流要付两次。`-k` 只留给 `Guard.ensureSocket()` 里"启动了但 `startupGrace` 秒内 socket 不通"的重启。
- **kickstart 不保证起了服务**：launchd 还把 job 记作在运行时（上一个实例正要退出），plain kickstart 什么也不做，
  也不报错。`waitForSocket(asked: true)` 会问 launchd 的 `state` 再要一次；别把这段当多余的删掉，也别把宽限后的
  `-k` 提前（见上一条）。经过在 FINDINGS「CUA 服务」。
- `-10005 codex app-server exited` 时 `ping` 仍成功，像"连上了但功能坏"；真实原因几乎总是 PATH 上没有可用的 `codex`。
- **往共用的日志里追加，要 `O_APPEND` 一次写完**：服务会同时起几个替身进程，`FileHandle` 先 seek 到末尾再写，踪迹里就丢行
  （实测六条丢一条）。审计日志同理，都走 `Files.append`。
- **Electron app 在后台时别信读回来的状态**：动作已经落地，截图和树却是旧的（FINDINGS「后台操作」）。看着没变就重发，
  结果是打两遍、点两次。先 `focus_app`，读到的状态和预期不符时隔一两秒再读，不要直接重试动作。
- **测试时别对没在运行的 app 调 `get_app_state`**：它会被启动并抢到前台，而且是用户默认配置的那个实例（测 VS Code 时
  就这样打开了用户自己的工作区）。要隔离实例就先自己起好（`open -g -n … --args --user-data-dir=…`），确认进程在了再读；
  VS Code 的 `--user-data-dir` 路径太长时它自己的 IPC socket 超限、起不来，用短路径。
- **只点刚读到的编号**：编号每次读都重排，凭上一棵树的印象去点，点到的可能是关闭按钮。
- 服务拒绝纯修饰键（`keyPressIncludedNoNonModifierKeys`）；键名按 xdotool（`Shift_L` 而非 `Shift`）。
- `frontmostApplicationChanged` 的触发条件没摸清：后台操作那轮测试一次都没遇到，所以它不是"目标 app 不在前台就报"
  （FINDINGS「后台操作」）。遇到了仍然是先 `focus_app` 再做。
- 截图是 JPEG，尽管 URL 带 `.png`；`StateText.mime(of:)` 按魔数判定，别写死。
- **不要对 extension host 的 socket 做 connect 试探**：早先的 host 只服务一个连接，断开即退出（试探后 JS 连接回
  `ECONNREFUSED`）；26.1120 的不退了，但目录里还有别的运行时的 socket，照样不碰。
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
- **判站点不用 `URLComponents`**：它和 Chromium 的读法不一样，`https://bank.example\@x.example/` 就是这样绕过名单的。
  走手写的 `Authorization.urlHost`，拿不准的回 `""`；名单条目走同一套，读不懂的整份策略拒用（FINDINGS「浏览器扩展 host」）。
- **比对来自 URL、策略文件、工具参数的文字，用 `PythonText` 按标量比**：`String` 的 `==` / `hasPrefix` 按字素和
  规范等价算（`é` 等于 `e` 加组合符；前缀后面紧跟组合符就不成立），`lowercased()` 对希腊词尾 σ 的结果也和记录不同；
  `JSONSerialization` 还会吃掉每个字符串开头的 U+FEFF，所以 `JSON.parse` 走 `Py.loads`，别换回去。
- **替用户启动应用的子进程别继承环境**：`open` 把自己的环境整个交给应用，宿主的会话令牌也在里面（实测，FINDINGS
  「Swift 引擎」）。`focus_app` 走 `Service.opener`，给的是 `Shell.plainEnvironment()`。
- **连着服务就是让它的事件 tap 留着**：第一次按键后 6 个，4 个拦着目标应用的键盘（FINDINGS「CUA 服务」）。常驻的东西
  （常驻进程、HTTP、stdio 会话）空闲后都要放手，别为了省那一两秒重连把空闲时间关掉。
- **HTTP：`Host` 别放开 `localhost`**：服务只绑 IPv4，别的进程绑得上 `[::1]` 的同一个端口，按 `localhost` 连的客户端会把令牌
  发给它（实测，FINDINGS「HTTP 传输」）。
- **HTTP：客户端发来的东西别进 `http.log`**：它是个文件，不是宿主自己的 stderr。记过一次方法名，拿着令牌的客户端就能往里写
  任意行。引擎的行经 `HTTP.Server.logLine` 压成一行、限长；处理出错不记方法名。
- **HTTP：听全部地址不能只开 `0.0.0.0` 一个套接字**：别的进程带 `SO_REUSEADDR` 绑得上 `127.0.0.1:同一端口`，本机客户端的
  令牌就送到它那里（实测，FINDINGS「HTTP 传输」）。每个地址各占一个，见 `HTTP.Server.listenAddresses`。
- **HTTP：监听搬了位置，令牌要跟着换**：旧位置空出来谁都能听，没改登记的客户端还在往那里送令牌。`installAgent` 里
  已经这样做，别为了「自定的令牌不要被换掉」改回去。plist 里的 `--bind` 也一律写明，不留给环境变量决定。
- **HTTP：排过队的请求，轮到时先看对方还在不在**：前一个调用卡在授权弹窗上，宿主等不及会重发，两个都执行就是点两次。
- **`launchctl bootout` 回来不等于 job 没了**：紧接着 `bootstrap` 同一个 label 会报 `5: Input/output error`。HTTP 的 agent 常驻着，
  每次都撞得上，所以卸载走 `HTTP.unload()`（等到 `print` 查不到），别换回裸的 `bootout`。
- **视图自己的 backing layer 上别挂 `mask`**：`makeBackingLayer()` 返回的那一层，`mask` 会被拿掉（画中画的阴影第一版
  就是整块没挖空，实测）。要挖空的层放在它下面当子层。
- **自带动画的控件要 `geometryGroup()`**：SwiftUI 的位置动画是每个画东西的叶子各按自己的事务算。控件带着
  `.animation(…, value:)`，那个值变的同时页面也在挪（设置页的「侧边栏」分段控件），里面的文字和滑块就和轨道走散
  （实测偏出 16–42 pt）。`Segmented` 现在整体随页面走，滑块按选中那格在控件里的位置画；别换回 `matchedGeometryEffect`。
- **深浅色切换的过渡是盖一张旧画面再淡出**（`Veil`，窗口根视图上的 `.fadesBetweenLooks()`）：应用自己改
  `NSApp.appearance` 时系统不做过渡，颜色又是画的时候才定的，动画修饰符插不了值。旧画面用 `layer.render(in:)` 画
  （`cacheDisplay` 漏过文字和控件）、sRGB。别改成给毛玻璃或整个窗口调透明度；外观没变时 `Veil.over` 什么都不碰，
  不然多调一次就把正在淡出的那张撤了（离屏里两个窗口各调一次，实测过）。
- **画中画的阴影是另一个窗口**（`PiPShade`，面板的子窗口，不收点击）：别改成把面板放大再画阴影，那样面板的边、拖动和
  缩放的位置都跟着变，阴影上的点击也会被面板吃掉。
- **画中画的采集别写回「显示器 + 只包含目标应用」**：系统会给那个应用的每个窗口加共享小药丸，盖住关闭 / 最小化 / 全屏，
  这三个按钮也从服务读到的树里消失，agent 就点不到了。现在是「显示器，排除其余应用」（`CapturePlan.Style.display`），
  旧的留在 `--pip-probe … --style=apps` 里做对照。
- **CUA Console 里要把别的应用带到前台，别用 `NSRunningApplication.activate()`**：它开着窗口（有程序坞图标）又不在前台时
  返回 `false`、什么也不动，从终端起的小程序还复现不出来。走 `NSWorkspace.openApplication`（`PiP.bringForward`）。
- **状态目录别放太深**：`<state>/daemon.sock` 超过 103 字节就没有常驻进程，`--call` 悄悄变成一次性的，服务每次调用完
  就退出（它画的光标也跟着没了）。要服务留着，用一个开着的 MCP 会话。
- **测试不真跑会动用户环境的命令**：`--remove-agent`、`--install-http`、`--remove-http`（label 是全局的，换了 HOME 动的也是
  用户那个）、不带 `CUA_INSTALL_DIR` 的 `tools/install.sh`（会换掉 `~/Applications` 或 `/Applications` 里那份）、对真实目录的 `--fetch-vendor` / `--install-vendor` / `--restore-vendor`、连真实扩展 host 的 `browser_*`。
  只比「会做什么」（`--debug-dump`）和临时目录里的结果；`vendor-*` 的 dump 只肯写临时目录。
- **测试文件别叫 `tests/http.py`**：跑 `tests/smoke.py` 时 `tests/` 在 `sys.path` 最前，它会顶掉标准库的 `http` 包。
- **测试里起引擎，`HOME` 也换成临时的**：审批锁在 `~/Library/Caches/codex-computer-use/approval.lock`，本机所有引擎都认它。
  回放用过真实的 `HOME`：引擎一「询问」就占住真锁，那一刻用户自己的会话被挡，真弹窗开着时回放也红，两个 smoke 并排跑
  互相红。只换状态目录不够。
- **`Service(…)` 不给 `hosts` 就是按本进程的父进程链判**：替别人干活的（常驻进程、HTTP）必须显式给，常驻进程每个请求
  换成调用方的、用完清掉。`authorize` 的 `hosts` 没有默认值就是为了这个，别加。
- **自检不看真实的父进程链**：`SelfTest.run` 一开始把 `Hosts.lookup` 换成「谁都是 launchd 的孩子、不在任何包里」，不然
  从哪个终端跑，哪个终端就成了宿主，结果因人而异。要链的检查自己给。
- **测试里别起真的 `cua --call` 当客户端**：常驻进程一拒绝（忙、设置不同、认不出调用方），它就自己干，去连真实服务、
  重写真实的启动代理。要「另一个进程」就用只会说 socket 的（自检里是 `/usr/bin/nc -U`）。
- **进程链别设步数上限、别在查不到时返回已找到的**：第一版 64 步封顶，套 65 层 `sh -c` 宿主就看不见了（审查发现，
  真实服务上 70 层复测过）；调用方发完请求就退出，链是空的，请求照跑。
- **按命令行找进程用 `Guard.processPattern`**：`pgrep -f <原文>` 会找到另一个正问同一句话的 `pgrep`。两份状态报告同时跑，各自
  看见「Codex 在运行」（于是拒绝自愈）和一个并不存在的服务进程（于是去杀它）。

## 5. 排障（按顺序试）

1. `--status`：`socketConnectable` / `bridge` / `appServerReachable` / `vendorDir` / `vendorHint`。
2. `--vendor`：运行时在不在、能不能用；没有就 `--fetch-vendor`。
3. `--preflight`：组件、服务、签名连接、app-server 逐项检查，查完不留服务。
4. `<state>/appserver-shim.log`（只记方法名）确认服务找到的 `codex` 是本项目的替身；`CUA_SHIM_DEBUG=1` 看方法名与错误。
5. `<state>/service.log`、`log show --last 5m --predicate 'process == "codex"'`（需非沙箱）。
6. HTTP：`--http-status`（装没装、起没起、端口）；`<state>/http.log`；起不来多半是端口被占或令牌文件的权限不对。

## 6. 扩展方式

- **加工具**：`Tools.swift` 的 `Catalogue.tools` 加 schema，`Service.handlers` 加实现；动作类用 `actionTool()` 注册
  （自带 `observe`），一次调用要发多个动作的照 `type_text` 用 `perform()` + `acted()`。`cua --selftest` 加对着假服务的
  一例；同步 `tests/smoke.py` 的 `EXPECTED_TOOLS`（要求完全一致）和 SKILL.md 的工具表；工具目录在回放里，`--bless`。
- **加失败提示**：`Hints.table` 加一行，自检里一例。只收出路实测过的；关键词取服务原话里只指这一种失败的一段，
  别拿错误码当关键词（`-10005` 下面有越界点击、过期编号、超时好几种）；`Next:` 只能是只读工具。策略拒绝
  （`EngineError.denied`）不带提示。
- **加宿主名单**：`Hosts.known` 加一行（bundle id 照应用的 `Info.plist` 写），自检里那张对照表同步。只收专门跑 agent
  的应用和终端；编辑器、浏览器不收，它们靠父进程链。怎么判用 `--debug-dump host-decide`（进程表从标准输入给，不看真进程）。
- **加替身的方法**：在 `AppServerShim.handlers` 注册，响应形状镜像真实的 `codex app-server`（用 §4 的探针对着真实的 CLI 取）。
- **换协议版本**：改 `Config.apiVersion`，重跑冒烟。
- **改回放里有的行为**（策略字段、授权顺序和拒绝的措辞、LaunchAgent、替身的方法、树的整理、`bridge.js`、工具的 schema 和
  动作、弹窗的文案和协议、策略文件的改写、常驻进程的协议、MCP 的应答、运行时的挑选和验签）：改完 `--offline` 会红，
  确认红的正是要改的那几项，再 `--bless`。
- **加环境变量**：会改变一次调用结果的，名字用 `Daemon.settingsPrefixes` 里的前缀，否则常驻进程会拿着旧设置替新调用
  干活；只影响常驻进程或监听自己的（`CUA_DAEMON_IDLE`、`CUA_HTTP_*`、`CUA_STDIO_IDLE`）加进 `Daemon.settingsExcluded`。
- **加策略字段**：`Policy` 加带默认值的属性、`Policy.from()` 加校验；要在管理界面里可编辑，`PolicyDraft` 的
  `init(policy:)` 和 `merged(into:)` 两处都要加，再加到页面上。
- **加 `--manage` 操作**：`Manage.operations` 和 `Manage.handlers` 各加一项；写操作必须先校验、原子写入、记审计。
- **改 HTTP 的进门规则**：规则在 `HTTP.inspectHead` / `inspectBody`，顺序就是代码的顺序。`SelfTestHTTP` 里每条规则两侧各
  一例、相邻两条的先后各一例，`tests/http_transport.py` 经真实套接字再过一遍。放宽任何一条之前先读 SECURITY.md。
  监听在哪、令牌能是什么在 `SelfTestHTTPPlace`。
- **加动画**：时长和曲线只写在 `Theme.swift` 的 `Motion` 里；会移动的东西读 `accessibilityReduceMotion`，开着时原地淡入。
  加完用 `--motion` 抓帧看一眼，离屏出图里每张图都是新挂的视图，不受动画影响。新开的窗口在根视图上加
  `.fadesBetweenLooks()`，切深浅色时才跟着淡过去。
- **加管理界面的页面**：`Page` 枚举加一项（标题、线条图标）并放进 `Page.groups`，`PageView` 的 `switch` 加一支，
  页面用 `SettingsPage(.xxx) { … }` 包起来（不整页滚动的用 `.pageColumn(fillsHeight: true)`，别自己写边距和宽度）；
  `Headless.runSnapshot()` 会自动画它，比窗口长的页面再加进 `-full` 那一组。
- **加设置项**：会影响 Computer Use 能做什么的是策略字段，走上面"加策略字段"，控件放进 `PreferencesView` 并绑
  `store.draft`；只管这个 app 怎么显示的是偏好：`Preferences` 里加键，页面上用
  `@AppStorage(键, store: Preferences.store)`（离屏出图时 `store` 换成一个空的 suite，所以别直接写
  `UserDefaults.standard`）。
- **改授权弹窗**：窗口在 `ApprovalPrompt.swift`，协议变了就把 `Dialog.promptProtocol` 和 `Info.plist` 的
  `CUAApprovalPrompt` 一起加一；风险提示的名单在 `Models.swift` 的 `RiskHint`，只是文案，不参与判定。
- **版本号**：改 `Config.version`（`build-app.sh` 和 release 的标签核对都读它）。`AppServerShim` 的 `userAgent` /
  `clientVersion` 是写死的，只影响 `initialize` 上报的字符串，重新提取组件时顺手同步。
