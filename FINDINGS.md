# 实测记录

改代码之前不必重新推导的事实：OpenAI 服务的协议和行为、macOS 的脾气、这个项目各部分实际怎么表现。每一条都是在本机
量出来或从二进制里读出来的，写明了条件；没测过的地方也写着没测。规矩和流程在 [AGENTS.md](AGENTS.md)。

## CUA 服务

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
  整次约 0.6 秒）。CLI 默认把请求交给常驻进程（见「CLI 常驻进程」），它替 CLI 留着这条连接，之后每次约 0.1 秒。
- **从没被连过的服务约 5 分钟后自己退出**：只 kickstart、没有客户端连上，两次实测在 318 和 316 秒后 `exit(0)`。
  所以 `--preflight` 在守卫检查之后还经桥连一次（`server.probe()`）：这才是端到端的检查，断开时服务也跟着退出
  （整次 1.05 秒，0.5 秒后 launchd 里已是 `not running`）。改之前它只 kickstart 再探 socket，状态页的按钮点一下，
  服务就白挂 5 分钟。
- **服务的显示名是 `ChatGPT Computer Use`**（`CFBundleDisplayName`；`CFBundleName` 和目录名仍是 `Codex Computer Use`，
  26.923 和 26.1119 都这样），窗口列表里的属主名也是它。`--manage vendor` 的 `service.name` 报这个名字，界面和文档里
  说"把权限给谁"时用它。系统设置里显示的是不是这个名字没有亲眼核对过。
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
- **请求面**：服务 26.1119（Codex 26.1120.50957 带的）共 42 个 `ComputerUseIPC*Request`，现用 5 个（list_apps /
  get_skyshot / policy / perform_action / frontmost_window）。`AppUsageRequest`、`PermissionRequest` 回 `-10003`
  （26.923 上测的）→ **TCC 状态无法经 IPC 查询**，只能从 `-10009` 推断。事件流、录音、Skysight 做过又删了，
  理由见 ARCHITECTURE.md §9，别重做。
- **26.923 → 26.1119 多了什么**（只比对了两份二进制的反射元数据，除 `observedHostnames` 外都没发过请求）：
  - 日历：`CalendarPlaceholderRequest`（回 `"not_implemented"`）换成了 6 个真请求——`CalendarListCalendarsRequest {}`、
    `CalendarListEventsRequest {startDate, endDate, calendarIDs, limit, cursor}`、`CalendarGetEventRequest {id}`、
    `CalendarCreateEventRequest {calendarID?, title, startDate, endDate?, isAllDay, location?, notes?, url?,
    recurrenceRFC2445?, attendees?}`、`CalendarUpdateEventRequest {id, …, span}`、`CalendarDeleteEventRequest {id, span}`
    （`id` 是 `{identifier, startDate, endDate}`，`span` 是 `thisEvent | futureEvents`），错误码多了
    `calendarInvalidRequest`，服务里多了 `calendarPermissionController`（要它自己的日历 TCC 权限）。和 Messages 一样会读
    用户的私人数据，**未经明确要求不要探**。
  - `skyshot` 多了 `observedHostnames: [String]?`：对浏览器 app 读状态时带回的域名，TextEdit 没有这个键。
    用一个空配置的 Chrome 临时实例放已知页面测过：它是**当前标签页**里顶层页面加所有内嵌框架（含嵌套的）的 host，
    排好序；后台标签页、页面上的链接不算；用服务按 `ctrl+Tab` 切标签后下一次读就换成新标签的；带 diff 的读和
    no change 的回复里照样有。域名不从树的文字里来（`www.iana.org` 在树里只显示成 `iana.org/…`）。IP 字面量的页面
    （`http://127.0.0.1:…`）回 `null`，`localhost` 和 `127.0.0.1.nip.io` 这样的名字照常报。Firefox、Safari 没测
    （开着的是用户自己的会话）。`server._refuse_denied_sites()` 拿它对 `browser.deny`：有被禁的就不交出树和截图，
    并把这个应用记进 `_shown_denied`，之后 `_perform()` 拒绝对它的动作，直到再读时已经没有被禁的域名。框架也算，
    禁掉一个常被嵌入的域名会连带挡住嵌它的页面。记号只在进程内：`refresh_policy()`（每个一次性请求开头）清掉它，
    好让常驻进程和一次性调用做的事一样，所以**命令行只拦读、不拦动作**。带 `observe` 的动作读回时被拦，按"动作已做、
    状态不可用"返回，不报成失败（否则调用方会重发）。只用禁止名单：可读 / 可操作名单套上来的话，`ask` 模式下换一个
    站就弹一次窗。
  - `ForegroundContext {processIdentifier, windowID?, appName, bundleIdentifier, windowTitle?}` /
    `ForegroundUpdate {observedAt, context?}`：前台变化的订阅，挂在 XPC 会话上（`foregroundSubscriptions`），
    JSON-RPC 这边没有对应的请求。`SenderContext` 多了 `foregroundOnly` / `appshotOnly` 两个按客户端类型的限制，
    本项目的连接不受影响（后台 TextEdit 打字照常）。
  - 协议版本仍是 `CodexComputerUseIPC-5`，动作枚举没变，app-server 方法面也没变（替身照常被调用）。
- **虚拟光标是服务画的一个窗口**（约 126×126pt）。26.1119 上对 TextEdit 测的：用 `CGWindowListCopyWindowInfo` 每 30 毫秒
  采一次窗口的位置、层级和前后次序——这个 shell 没有屏幕录制权限，量到的是窗口，不是像素：
  - 第一次指针类动作（`click`、`scroll`、`drag`、`select_text`）时出现并移到目标处；`get_app_state`、`type_text`、
    `press_key` 不创建它也不移动它。
  - 目标 app 在后台时它在普通层级（layer 0），排在目标窗口的正上方：目标窗口哪里被别的窗口盖住，它也在哪里被盖住。
    目标 app 到前台后升到 layer 102，离开前台又回到 0。
  - 拖拽、按编号点文本区之后，它有时落到目标窗口**下面**（拖拽那一下目标窗口被提到最前约 40 毫秒），下一次指针动作
    才回到上面。
  - 服务活着它就留着（最后一次动作 46 秒后还在）。一次性调用里服务随调用结束退出，窗口只存在 0.1–0.5 秒。
  - 服务里有 `feature/computerUseCursor`、`feature/computerUseAlwaysSimulateClick`（默认优先走无障碍动作，不模拟点击）
    这些开关，走 Statsig，没碰过。
- **Codex 的画中画是两个进程合起来做的**（读的是 Codex 26.1120.50957 的 `sky.node`、`app.asar` 和服务 26.1119 的
  字符串与反射元数据，没有运行过；openai/codex#37115 里的日志对得上）：
  - **服务是生产方**。`RemoteHostedPIPWindowRenderer` 用 ScreenCaptureKit 的 `SCStream` 采目标窗口，帧送进一个
    `AVSampleBufferDisplayLayer`；另开一路 `SCStream` 采服务自己的虚拟光标窗口，放进叠在上面的第二个
    `AVSampleBufferDisplayLayer`（画中画里因此看得到光标）；`RemoteHostedPIPWindowGeometryObserver` 用无障碍通知跟着
    窗口的大小。这些图层挂在一个远程 CoreAnimation 上下文（`SAIRemoteLayerContext`，即 `CAContext`）的根图层下。
  - **Codex 桌面版是宿主**。原生模块 `Resources/native/sky.node` 里的 `RemoteHostedPIPContentService` 开一个自己画的
    浮动窗口 `PIPStackWindow`（不是 AVKit 的画中画，两边都没链接 `PIP.framework`），用 `CALayerHost` 按 `contextID`
    把服务那棵图层树嵌进来——画面不经过宿主进程拷贝。
  - **连接**：宿主带着一个 Mach 会合端口给服务进程发引导消息（`com.openai.codex.remote-hosted-pip.bootstrap`），服务
    回一个私有的 `NSXPCListenerEndpoint`，宿主确认回复来自预期的进程后才连。之后是两个 ObjC 协议：服务调宿主的
    `SAIRemoteHostedPIPContentHostXPCProtocol`（`publishPresentationWithID:threadID:turnID:contextID:width:height:`、
    带 CA fence 的 `prepareOperation…fencePayload:` / `completeOperation…` 用来同步缩放、`invalidatePresentationWithID:`、
    光标位置），宿主调服务的 `SAIRemoteHostedPIPContentProducerXPCProtocol`（`noteInteraction…`、
    `performActionWithPresentationID:kind:` 如点击后聚焦真窗口、`didEndStream…`）。
  - **第二条路**：服务还能用 VideoToolbox 把帧编码（`RemoteHostedPIPVideoEncoder`），经
    `publishFrameWithPresentationID:videoData:decoderConfiguration:codec:timestamp:isKeyFrame:` 推给宿主，宿主交给页面里的
    JS 在对话界面里放同一路视频，这时原生的那叠窗口隐藏（`shouldHideNativeStackForDOMVideo`）。
  - **界面**：一叠卡片，每个任务的每个窗口一张（按 thread / turn 记），可拖动、缩放、吸附，能停在 Codex 窗口旁或
    「宠物」浮层上；点卡片把真窗口调到前面；回合结束卡片带一个完成效果后过期。
  - **开关**：app 这边是服务器下发的 `cuaPIP`（包里的默认值是关），服务这边是 `feature/computerUsePIP`，用户配置里还有
    `[desktop] computerUseAlwaysHidePictureInPicture`。
  - **本项目用不上它**：42 个 JSON-RPC 请求里没有一个和它有关，端点只交给通过引导的宿主，回合也是 Codex 的 XPC 会话
    报给服务的。想要画中画只能自己做，能照搬的是服务那一半的做法（`SCStream` → `AVSampleBufferDisplayLayer`，光标另采
    一路叠上去）：采集和显示放在同一个进程里，跨进程那一半就不需要了，代价是那个进程要有屏幕录制权限。
    CUA Console 里照这个思路做了一份，见「管理界面」的「画中画」。
  - `AppStartCapture` / `AppNextCaptureUpdate` 看字段（`animationTarget`、`transitionSnapshotHeight`…）是 Appshot 的截取
    动画，不是串流；没发过请求。

- **连着调用偶尔卡 10 秒，多半是 kickstart 被 launchd 当成了空操作**：一次性 CLI 连着调，三十来次里卡了三次（10.7 s，正常
  1.7 s）。`/var/log/com.apple.xpc.launchd/launchd.log`（本用户可读）里，上一个实例 `exited` 之后十秒没有任何记录，
  然后才是 `-k` 起的那次：没有平时那行「Pushing respawn out by 1 seconds」，推断是 kickstart 到的时候 launchd 还把这个
  job 记作在运行（对在运行的 job，不带 `-k` 的 kickstart 本来就什么也不做）；实例随后退出，就没人再起它，直到 `STARTUP_GRACE_S`。之后二百多次调用没再出现，
  自然复现不了。对策在 `guard.wait_for_socket(asked=True)`：等到 0.5 秒和 2 秒时问一次 `launchctl print` 的
  `state`，是 `not running`（没在跑、也没排上启动）就再 kickstart 一次。验证用的是等价的情形：不 kickstart 直接等，
  0.8 秒后服务起来（冒烟里两个引擎各一项）；**真碰上那个时间窗时这条路走没走到，没见过**。
- **服务装的事件 tap，连接在它就在**（2026-11-29，`CGGetEventTapList`，TextEdit 的一份临时文稿）：第一次读状态后 1 个
  （只监听，mask `240040a`）；第一次 `press_key` 后 6 个，其中 4 个会拦事件：目标应用上两个（HID，mask `182000` 和
  `1c00`，后者是按键）、ViewBridgeAuxiliary 上一个（`1c00`）、全局一个（`200000`），另有两个只监听的。再按两次还是 6 个，
  不累加。会话开着空闲 60 秒一个不少；会话一关，服务 2 秒内退出，6 个全没。也就是说谁连着服务，谁就让这些 tap 留着：
  常驻进程和 HTTP 是空闲 600 秒放手，stdio 的 MCP 会话原先从不放手，宿主开多久它们留多久。lcu 记过漏清时全系统每个
  按键打两遍（`research/2026-11-29-lcu.md`），本机没见到，也没去试。
- **stdio 会话空闲就放开服务**：`CUA_STDIO_IDLE` 秒（默认 600，`0` 是不放）没人问，就 `shutdown()`（放掉桥和浏览器
  连接）。实测设成 8：空闲 14 秒时会话还开着，服务进程没了，tap 是 0；之后一次 `press_key` 照常成功（引擎自己重连、
  重开会话），tap 回到 6；再空闲又没了。代价是下一次调用多 1–1.7 秒，下一次读状态是整棵树。lcu 的做法是发
  `ComputerUseIPCCodexTurnEndedRequest` / `AppStopRequest`，那要回合号，还要先读带「电脑历史」的状态请求，这里没用。

- **服务对不认识的应用回 `Invalid app: <原样的名字>`**（2026-11-29，名字、bundle id、路径三种写法都是）。技能说明里
  一直写的 `-10007 runningApplicationNotFound` 这次没出现，什么情况下出没测。同一个 bundle id 装了两份时回
  `Ambiguous app identifier '…'. Multiple apps share this bundle identifier: <路径…>. Use an app name or full app path.`
- **`-10005` 是一类错误的码**：`-10005 cannotClickOffscreenElement`、`-10005: 99999 is an invalid element ID`、
  `-10005 timeoutReached`（目标应用一启动就退出）、`-10005 codex app-server exited` 都是它。按码给提示会给错，
  `Hints.table` 只认原话。

## 后台操作

目标 app 在后台、前台是别的 app 时逐项测过；除另注明的以外，前台 app 全程没变。

- **不要求目标 app 在前台**，动作也不会把它带到前台。`frontmostApplicationChanged` 在这轮测试里一次都没出现。
- **`get_app_state` 遇到没在运行的 app 会把它启动，并且带到前台**；已在运行的不动。
- **`get_app_state` 会把最小化的窗口还原**（TextEdit 只剩一个窗口、`super+m` 最小化之后量的：读之前屏幕上 0 个窗口，
  读之后 1 个），前台不变。后台对标题栏做 `drag` 没有挪动窗口。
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

## 浏览器扩展 host

- **数据面**：CUA socket 里没有任何浏览器请求。浏览器能力来自 Codex 的 Chrome 插件
  （`~/.codex/plugins/cache/*/chrome/<ver>`，登记在 `~/Library/Application Support/OpenAI/Codex/chrome-native-hosts-v2.json`；
  接口清单以 `<plugin>/docs/api.json` 为准）。
- **插件装没装只看 extension host 二进制**（`browser.plugin_paths()`）：登记文件里某一项的 `extensionHostPath` 存在，
  或缓存目录下有 `chrome/<ver>/extension-host/macos/<arch>/<名字>`。别拿 `scripts/` 里的文件当依据：26.1120 的插件
  已经没有 `browser-service.mjs`，旧的判断（要求它和 `browser-client.mjs` 同时在）因此把装好的插件报成了
  `(not installed)`，而浏览器工具其实一直能用。这个判断只用于 `browser_status` 和状态报告，不拦任何调用。
  状态报告另给 `browserPluginVersion`、`browserHosts`（此刻有几个 host 在跑，靠 `lsof` 数，不连）和 `browserApps`
  （这些 host 各是哪个浏览器拉起的，`browser.connected_browsers()`）。
- **这是两样东西，别混着叫**：浏览器里的是 OpenAI 的 ChatGPT 扩展（Chrome 商店 id `hehggadaopoacecdllhhajmbjkdcmajg`，
  Edge 商店另有一个 id）；本机上的是 Codex 桌面版装的插件包，里面的 native host（`ChatGPT for Chrome`）才是本项目连的
  对象。Codex 把清单 `com.openai.codexextension.json` 写进各浏览器的 `NativeMessagingHosts` 目录（本机实测有 Chromium、
  Chrome for Testing、Vivaldi、Opera 四处），扩展一连接浏览器就按清单启动 host，所以 **host 的父进程就是那个浏览器**：
  `connected_browsers()` 用 libproc（`proc_pidinfo` 取 `pbi_ppid`，`proc_pidpath` 取路径，认第一个 `.app`）读出名字，
  读不到（沙箱里）就是 `None`，不影响计数。没有品牌的 Chromium 分支读的是 `…/Chromium/NativeMessagingHosts`，
  ego lite 就是这样连上的。扩展只有 Chromium 内核的版本，Firefox、Safari 走不了这条路。状态页因此分成
  「浏览器扩展」（已连接 · 浏览器名）和「本机组件」（已安装 · 版本）两行。
- **插件 `browser-service` 那条路走不通**（别再试）：即使给 node_repl 配齐 `NODE_REPL_TRUSTED_SERVICES`、
  `NODE_REPL_REQUEST_META`（`x-codex-turn-metadata` 里要有 `session_id`/`turn_id`）、`BROWSER_USE_BACKEND_PATHS`
  等，`agent.browsers.list()` 仍返回 `[]`，失败原因被吞掉。现行实现直连 extension host。
- **会合**：扩展一连接，浏览器就拉起 native host，它绑 `/tmp/codex-browser-use/<uuid>.sock`。目录里多是死文件，
  还混着别的运行时的 socket：**只认 `lsof` 显示由 host 进程持有的**（`lib/browser.host_sockets()`），不做 connect 试探（AGENTS.md §4）。
  早先的 host 断开就退出；26.1120 的不退：同一个 host 进程先后接了十几个会话，pid 和 socket 都没变。引擎按 socket 新旧挑 host，
  所以一个很久没重启的 host 排在后面。
- **必须经 node_repl**：裸 Python 能 connect 但被 host 丢弃。协议同为 4 字节小端长度前缀 + JSON-RPC 2.0，每个请求带
  session 信封 `{session_id, turn_id, session_context:"live"}`，params 里显式给的 id（`turnEnded`）覆盖信封。
  `HELPERS` 每个内核只注入一次，JS 侧只连 Python 给的候选。
- **方法面**：`ping`、`getInfo`、`getUserTabs`、`getTabs`、`claimUserTab({tabId})`、`attach`/`detach`、
  `executeCdp({target:{tabId},method,commandParams})`、`turnEnded({session_id,turn_id})`。**没有**
  `initialize`、`executeTabRead`、`getCommittedTabUrl`、`navigate`、`closeTab`（回 `No handler registered`）；
  `executeUnhandledCommand` 的 `browser_user_*` 一律不支持。
- **读 / 导航 / 点击都走 CDP**：`claimUserTab → attach → executeCdp(Runtime.evaluate | Page.navigate) → detach →
  turnEnded`。导航后轮询 `document.readyState`；点击是 `querySelector(sel).scrollIntoView(); el.click()`。
- **扩展 1.26.1120 起 `attach` 必须带 `networkPolicy`**，不带就回 `Browser attachment requires a network policy`，读、导航、
  点击全挂（`browser_tabs` 不受影响，所以只跑 `--browser` 看不出来）。形状是 `{constraints: [{mode: "allowlist"|"denylist",
  kind: "origins"|域名, patterns: [...]}], timeoutMs?}`；空列表等于浏览器侧不拦，两边引擎现在传的就是这个
  （`ATTACH_NETWORK_POLICY` / `HostClient.attachParams`）。约束一旦非空，扩展就要求站点权限是「在所有网站上」，而且标签页里
  已有名单外来源的 frame 时 attach 直接失败，所以没把 deny 名单交给它。这类错误归成 `network policy refused`。
- **不碰用户浏览器的实测办法**：另起一个实例（`open -g -n -a <app> --args --user-data-dir=<临时> --no-first-run
  --load-extension=<扩展目录的拷贝> --remote-debugging-port=0`）。装好的扩展 `manifest.json` 带 `key`，拷贝加载后 id 不变，
  native host 清单的 `allowed_origins` 认它；临时配置目录的 `NativeMessagingHosts/` 里放一份清单。ego lite 新配置停在
  `chrome://onboarding/`，没有普通窗口，命令行带的网址不开、`getUserTabs` 是空的：标签页用调试端口开
  （`PUT http://127.0.0.1:<DevToolsActivePort>/json/new?<网址>`）。引擎取最新的 socket，开每个会话前确认最新的 host 的父进程
  是这个实例；测完按 pid 结束它。**别杀测试用的 host**：新 host 起来前引擎会退到用户那个。
- **哪些浏览器能这样测**：ego lite 0.6、Brave 156、Edge 155 认 `--load-extension`，两个引擎的读、点、导航都过，`browser_status`
  报 `brave` / `edge`。Chrome 158 不认（Google 品牌版从 137 起关掉了），配置里根本没登记这个扩展，只能用商店装的测。
- **Chrome 用商店装的扩展测过**（2026-11-29，Chrome 158.0.8127.88，扩展 1.26.1120.11331）：临时配置照上面起（去掉
  `--load-extension`，网址给商店页 `chromewebstore.google.com/detail/hehggadaopoacecdllhhajmbjkdcmajg` 和测试页），
  用户在那个窗口里点安装，不用登录（装完它自己开一个 chatgpt.com 的登录页，不理它）。`<配置目录>/NativeMessagingHosts/`
  里的清单照样生效，扩展的 service worker 起来后 host 由这个 Chrome 拉起。两个引擎的 `browser_status`（`chrome` /
  `Chrome`）、列标签页、读页面、`browser_click`、`browser_navigate`（去一个不存在的页，读回 404 页的标题）和导航
  回来都一致。非默认配置目录下 `--remote-debugging-port` 可用。
- **真浏览器里量到的边角**（两个引擎一致）：6 万字的页面截到 40000 个码点，切口在 emoji 上也不留半个代理对；跳到不许读的
  站点只回 `host` 和一句提示（原先只去掉标题、网址照回，而回调网址里可能带 `code`，已两边同改）；按住标签页时收到 SIGTERM 会先释放；被 SIGKILL 时 node_repl 约 1 秒后自己退，占用留在
  扩展里，新会话收到「还被之前的会话占着」，别的标签页照常。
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
  要 `lsof -nP -U -Fpcn` 全量列出、按 `n` 字段对路径（`lib/browser._socket_holders()`，约 30ms；`p` 是持有者的 pid）。
- **URL 站点解析不能用 `urlsplit`**：Chromium 按 WHATWG URL 解析，与 `urllib.parse.urlsplit` 在多处给出不同站点——`\` 结束
  authority（`https://bank.example\@x.example/` 在 `urlsplit` 下判成 `x.example`，Chromium 实际加载 `bank.example`，可同时绕过
  allow 与 deny）、尾点（`bank.example.` 不命中 `bank.example`）、`%` 编码主机（`bank%2Eexample`）、全角等非 ASCII 域名的 IDNA
  映射（`ｂａｎｋ.example`）、单整数或十六进制 / 八进制 IPv4（`2130706433`、`0x7f.1`、`0177.0.0.1` 均落到 `127.0.0.1`）、非规范
  IPv6 字面量，且 `urlsplit` 自身在不同 Python 版本间行为不一致（`http://[::1]:80@c.example/` 在 3.9 取 `c.example`，3.14 抛
  `ValueError`）。现两套引擎共用同一手写严格规则（`config.url_host` / `Authorization.urlHost`）：去首尾空白后含控制字符、空格或
  DEL 即拒；只认 `http(s)://`；authority 止于首个 `/ \ ? #`，取最后一个 `@` 之后；端口只认空或 ≤65535 的 1–5 位 ASCII 数字；
  方括号主机只认 Chromium 序列化的唯一小写 RFC 5952 IPv6（不含 `%` 与内嵌 IPv4，去括号返回）；其余主机禁非 ASCII、`%` 与
  `# / : < > ? @ [ \ ] ^ |`，小写并去全部尾点，末段为纯数字或 `0x` 十六进制时只认无前导零的四段十进制 `0..255` IPv4；不确定一律回
  `""`。`browser.{read,write,deny}` 走同一套规则（允许 `*` 或前导 `*.` 加无括号主机，空白项丢弃，其余无法归约为合法模式的条目直接
  拒绝加载和写入策略）；`browser_click` 与 `denied_hosts` 比对 `location.hostname` / `observedHostnames` 时同步去掉外层方括号与尾点。

## 授权

- 不校验：只读的 `list_apps` / `frontmost_window` / `browser_status`，以及 `browser_release`（清理动作永不拦）。
  其余按 app（`policy.authorize()`）或按站点判定。
- **按站点**（`policy.authorize_browser(policy, level, url)`）：`browser.{read,write,deny}` 是域名列表，
  `config._browser_rules()` 归一化（小写、去尾点、贴 URL 只取 host；形状不对拒绝启动）。`write` 蕴含 `read`；
  `deny` 最先判，`*` 连非 http(s) 页也拦；`ask` 按站点弹窗，记住的审批键是 `browser:<level>:<host>`；顶层 `deny`
  里的 `"browser"` 是总开关。判定用标签页**自己的 URL**（`getUserTabs`），事后复核：读到的页面换了站点要重判，
  点击表达式带 `location.hostname` 守卫，跳转落到不可读站点就丢掉 title。审计记 host，不记完整 URL。

- **审批弹窗由谁画**（`dialog.ask(subject, …)`）：先 `console_helper()` 找 CUA Console——本程序所在的 `.app`（引擎装在
  app 里时就是它自己那个包）→ `~/Applications/CUA Console.app` → `/Applications/CUA Console.app`，要求 `Info.plist` 的
  bundle id 等于 `config.CONSOLE_BUNDLE_ID` 且 `CUAApprovalPrompt == dialog.PROMPT_PROTOCOL`（没有这个键的旧版 app 不认识
  `--approve`，会打开主窗口并且不退出）。找到就 `<CUAConsole> --approve`：stdin 是 subject 加 `timeout` / `minutes` /
  `language` 的 JSON，stdout 最后一行是 `{"answer": "deny|temporary|always|timeout"}`。退出码非 0、输出不是这四个词、
  起不来 → `console_answer()` 返回 `None`，改由 osascript 问；只有它拖过 `timeout + PROMPT_GRACE_S` 才算 `timeout`（窗口
  已经在屏幕上摆了那么久，再问一遍等于等两次）。两条路都在同一个 `_pending()` 锁里。实测：从终端和从脱离终端的进程
  （`start_new_session=True`、无 stdin、cwd `/`，常驻进程就是这样起的）调它都能弹出来，期间 `lsappinfo front` 是
  `CUA Console`（bundle id 就是 console 的，所以 #13 的拒绝也盖住它），3 秒超时约 3.3 秒后返回，前台回到原 app。
  窗口本身：「拒绝」是默认按钮兼 Esc，两个允许按钮出现后 0.8 秒内不可点（防误触），`.modalPanel` 层级、所有空间可见。
- **osascript 回落**（`dialog._system_dialog()`）：`display dialog`，参数经 `on run argv` 传入（不拼进脚本，免转义），
  默认 / 取消按钮都是「拒绝」（取消返回 `-128`），`giving up after` 超时返回 `gave-up`。脚本先 `activate`：实测弹窗期间
  `lsappinfo front` 是 `osascript`，关掉后焦点回原 app。注意 CUA 的 `FrontmostWindow` / `list_apps` **看不到**
  osascript（它不是 app 包），查前台别用它们。
- **锁与记录**：锁文件固定在 `~/Library/Caches/codex-computer-use/approval.lock`
  （`{pid, until}`，与 `CUA_MCP_STATE_DIR` 无关，所有进程共用），`authorize()` / `authorize_browser()` 开头检查；
  进程已死或过期即视为无锁。两种允许的去处不同（`policy._ask()`）：
  - 「始终允许」→ `policy._allow_for_good()` → `config.add_to_policy()` 把它加进策略文件的名单（应用进 `allow`，
    网站按级别进 `browser.read` / `browser.write`；文件里别的键原样留着，写入仍走 `write_policy()` 的校验和原子替换），
    同时加进本进程手里的 `policy`，审计多记一条 `allow_listed`。不进 `approvals.json`，也不进 `_session_approvals`。
  - 「允许 N 分钟」→ 临时放行：`{"until": epoch}` 同时放在 `policy["_session_approvals"]`（内存）和 `approvals.json`
    （`config.approval_active()` 判有效，`save_approval()` 顺手清掉过期项）。
  - `persist: false`，或者策略文件改不了（读不出来、写不进去）时，「始终允许」只记在本进程的内存里（`"accepted"`），
    进程结束就没了。`approvals.json` 里只有 `{"until": …}` 算数：`load_approvals()` 丢掉别的条目，早先版本留下的
    `"accepted"` 因此不再生效，下一次写入时从文件里消失。
  每次弹窗的回答都写审计。询问只有屏幕弹窗一种：由 MCP 客户端代问（`approvals.prompt: "client"`）已删，旧策略
  文件里的这个键被忽略，界面保存时顺手去掉。文案按 `defaults read -g AppleLanguages` 选中文或英文。
- **真弹窗由用户答过一轮**（2026-11-29，八次，每次一份全新的临时策略和状态目录；脚本只看引擎做了什么）：
  - CUA Console 画的窗口（应用，TextEdit）：Python 引擎（从 app 包里跑）答「拒绝」和「允许 30 分钟」，Swift 引擎答
    「始终允许」和不答（15 秒超时，15.7 秒返回 `Nobody answered the approval dialog within 15s`）。
  - 系统弹窗（找不到 Console 时的 `osascript` 回落，网站 `127.0.0.1`）：Swift 引擎读 / 拒绝、写 / 允许 30 分钟，
    Python 引擎读 / 始终允许、写 / 超时（17.8 秒）。
  - 八次都和回答对得上：拒绝和超时什么都不写；临时放行进 `approvals.json`（30 分钟）；始终允许进策略文件对应的
    名单并记 `allow_listed`；放行之后同一个调用不再问。弹窗开着时另一个引擎的调用 0.3–0.7 秒内被拒
    （`An approval dialog is waiting for the user`），不另弹；锁文件事后都不在。
  - 应用的授权要先经服务解析目标，所以得有服务；网站的只要 `node_repl`。想逼出系统弹窗又不动 launchd：换一个 `HOME`
    （里面把 `.codex-computer-use/vendor/macos` 链到真的运行时、`CODEX_HOME` 指真的 `~/.codex`），Console 就找不到了。

- **agent 的宿主永不驱动**（2026-11-29，`Hosts`）：
  - 父进程链量过：Claude Code 里的 shell 往上是 `zsh ← claude ← -zsh ← /usr/bin/login ← iTermServer-3.7.9 ←
    /Applications/iTerm.app/Contents/MacOS/iTerm2`。`iTermServer` 在 `~/Library/Application Support/iTerm2/`，不在任何
    应用包里；`login` 属于 root，路径可能读不到。所以父 pid（`sysctl`）和路径（`proc_pidpath`）分开取，读不到路径不停。
  - 名单里本机核对过标识的：Claude（`com.anthropic.claudefordesktop`）、Claude Code（`com.anthropic.claude-code`，在
    `~/Library/Application Support/Claude-3p/claude-code/<版本>/claude.app`）、Codex（`com.openai.codex`，装出来叫
    `ChatGPT.app`）、DeepSeek Harness、Terminal、iTerm2。其余本机没装，标识照 lcu 的名单，没核对。
  - 经真实服务：拿一个自己编的小应用当宿主（它启动的 `cua` 以它为父进程），策略是空名单的 allowlist，所以什么都不会
    被启动。直接调用回「不在名单」；经小应用调用回 `HostProbe hosts the agent that is asking…`，`mode: open` 也一样；
    Claude.app 按标识、名字、路径都回 `is an app agents run in…`；iTerm2 轮不到本地，服务先回
    `not allowed … for safety reasons`。
  - 常驻进程：同一个进程（同一个 pid，每次 0.02 秒）交替答直接调用和经小应用的调用，各按各的链（`LOCAL_PEERPID`）。
  - 链上每个进程在几层 `.app` 里就算几个宿主（Electron 的 helper 和它外面的应用各算一个）。只认「在包里」的话，
    Xcode 里的 agent 就点不了 Simulator（它在 `Xcode.app/Contents/Developer/Applications/`），审查时测出来过。
  - 链走不到 launchd 就算未知，未知时全拒。读链的两个调用在本会话的沙箱里也通，root 的 `login` 连路径都读得到；
    70 层 `sh` 夹在中间照样走到头（一次性 1.8 秒里的零头，常驻进程 0.2 秒），所以正常环境不会落进「未知」。
  - 只比标识和路径，不比名字：`iTerm.app` 管自己叫 iTerm2，VS Code 的包叫 `Visual Studio Code.app`、名字是 Code。
    服务既没给标识也没给路径的目标（没见过，只是代码里留着这条路）没法和宿主区分，调用方有宿主时不驱动。
  - 宿主守卫不挡正常使用：从 iTerm2 里读 TextEdit 照常放行。
  - stdio 会话（经小应用起一个 MCP 会话）也量过：宿主、名单、找不到应用时的提示三种回答都对。
  - 管不到的：调用方把帮手从父进程链上摘出去（双 fork、交给 launchd）就只剩名单；tmux / screen 里的祖先是它的
    server；HTTP 只有名单；用户放行的应用在判定和动作之间被换成指向别处的链接（引擎交给服务的是路径）。

## CLI 常驻进程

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
- **状态目录太长就没有常驻进程**：`<state>/daemon.sock` 超过 `sun_path`（103 字节）就 bind 不上，两个引擎都悄悄退回
  一次性调用（`--status` 的 `cliDaemon` 是 `not running`，每次 0.7–1.1 秒）。默认目录不会，拿很深的临时目录测时会：
  这时服务每次调用完就退出，要它留着（比如看它画的光标）得用一个开着的 MCP 会话。
- **退出**：空闲 `CUA_DAEMON_IDLE` 秒（默认 600）、`--stop-daemon`、SIGTERM / SIGINT、程序文件变了。退出时走
  `server.shutdown()`，socket 文件删掉，服务随之退出。`--remove-agent` 先停它，免得留下一个连接已断的后台进程。
  同一状态目录靠 `daemon.lock` 的 `flock` 保证只有一个。
- **接受之后断了不重跑**：常驻进程回了 `accepted` 又在答复前消失，`daemon.call()` 抛 `Lost`，CLI 报错并提示先
  `get_app_state` 看一眼——动作可能已经执行。
- unix socket 路径上限 103 字节，状态目录太深时常驻进程起不来，CLI 自动留在一次性路径。

## 管理界面（CUA Console）

- **`--manage` 是它读写策略和审批的唯一入口**：`paths`、`status`、`policy-get`、`policy-set`、`approvals`、
  `approval-revoke`、`vendor`、`vendor-feed`，输出 JSON，失败时退出码 1 加 `{"ok": false, "error": …}`。`policy-set` 走
  `config.write_policy()`：先过 `policy_from()`（和启动时同一套），再查几样启动时会被悄悄当成空或默认值的（名单不是
  字符串列表、`screenshots` 取值不对、`audit` / `approvals` 不是对象），通过后 tmp + `os.replace` 写入，不认识的键留在
  后面。`status` 只报告，不拉起服务；`vendor-feed` 要联网（超时 30 秒）。写操作记审计。
- **策略随改随生效**（`server.follow_policy_files()`）：非 one-shot 的 server 每次工具调用前比对策略文件和
  `approvals.json` 的 `(mtime_ns, size)`。策略变了就重读并保留会话内的审批；读不了就记下 `_policy_error`，除
  `computer_use_status` / `browser_release` 外一律拒绝，直到文件修好。`approvals.json` 变了且 `persist` 开着，就把文件里
  已经没有的审批从内存里去掉——所以撤销能打到正在运行的 MCP 会话；`persist` 关着时审批只在内存，界面看不到也撤不掉。
- **引擎在 app 包里**：`build-app.sh` 把技能目录整个 rsync 进 `Contents/Resources/skill/codex-computer-use/`，再临时签名。
  实测用包里的引擎跑过快照和自检后 `codesign --verify --deep` 仍然通过，包里 0 个 `.pyc`。`Engine.locate()` 的顺序：
  `CUA_CONSOLE_ENGINE`（测试）→ 包里那份 → 包外运行时（`swift build` 的裸二进制）才退到 `<state>/bin/codex` 里写的
  那份和技能目录。解释器：`<state>/bin/codex` 最后一行里的那个（已知能用），否则 Homebrew 的 `python3`，再否则
  `/usr/bin/python3`——后者在没装命令行工具时是个会弹安装框的桩，所以只在 CLT 或 Xcode 的 python3 存在时才用。
  GUI 进程的 PATH 只有 `/usr/bin:/bin:/usr/sbin:/sbin`，不能靠 `env python3`。
- **两份引擎会互相顶**：`daemon.build()` 的摘要含程序路径，包里那份和技能目录里那份轮流 `--call` 时常驻进程每次都被判
  `stale` 重启（实测：换一份的那次约 0.7 秒且常驻进程换了 pid，同一份接着调 0.1 秒）；`<state>/bin/codex` 也会被后来者
  改写成自己的路径。不出错，只是慢。app 自己不发 `--call`，所以只有用户把 MCP、Skill、命令行分别指到两份时才会遇到；
  「说明」页因此让他们都指到包里那一份。
- **草稿不能冲掉引擎写的名单**：弹窗里的「始终允许」由引擎写进策略文件，这时界面可能有没保存的修改。
  `Store.reloadPolicy()` 发现草稿是脏的，就用 `PolicyDraft.adopt(additionsIn:since:)` 只把文件里新多出来的名单项并进
  草稿；`Store.promote()`（临时放行改成进名单）同样把那一项加进草稿。策略文件读不了时 promote 禁用，否则会用近乎
  空的策略覆盖坏文件。
- **运行时页的「项目已验证」按当下的名单判断**（`server._vendor_provenance()`），不看下载时写进 `provenance.json` 的
  `verified_pin`：版本总是先下载、冒烟通过之后才进 `VERIFIED_VERSIONS`，那个标记因此永远是假（界面曾经照它显示
  「未经项目验证」）。
- **侧边栏**：图标列在展开和收起时是同一个位置（`Sidebar.iconInset`，图标正中就是 68pt 图标栏的正中；窗口左上三个
  按钮到 59pt 左右结束，栏再窄就伸进内容区了），文字留在原位靠透明度淡出、被 `clipped()` 裁掉，所以收起只是宽度在变，
  没有东西横移。收起按钮不属于侧边栏：它是 `RootView` 上的一个浮层，钉在窗口左上三个按钮的右边
  （`Sidebar.toggleOrigin`，Mac 上的惯例位置），展开时压在侧边栏上，收起时压在页面顶上那条空白里，窗口里的位置不变。
  它换过三次地方：展开在侧边栏右上、收起滑到左下——真窗口里按钮先到位、下面的行还在路上，叠在一起（离屏抓帧里
  看不出来）；顶上单独一行——随图标横移 5pt；侧边栏最底下——不动了，但离用户找它的地方太远。别再让它或图标在两种
  状态之间挪位置。动画由 `RootView` 上的 `.animation(Sidebar.motion, value: collapsed)` 统一给；
  别改回 `withAnimation { collapsed.toggle() }`：`@AppStorage` 的写入不带上那次事务，三个入口都不会动。会随收起消失的
  东西照 `SidebarItem` 用透明度，别用 `if compact`。
- **所有页面同一列**：整页滚动的用 `PageScroll`（`SettingsPage` 包着它），不滚的用 `.pageColumn(fillsHeight: true)`。
  列随窗口变宽，到 `Theme.pageWidth`（960pt）为止，再宽就居中。离屏图里量的：1100pt 宽的窗口里九个页面的列都是
  234–1055pt，1500pt 宽时都是 364.5–1324.5pt，深浅两套一样。两处容易错：
  - **常驻滚动条占 15pt，而且内容不超出时不出现**（接着鼠标，或系统设置里选了「始终」）。所以列一律按「页面宽度减去
    滚动条」居中：`pageColumn` 右边留出 `Theme.scrollerWidth`，`PageScroll` 按整页宽度排版再靠左放，滚动条出现时盖住的
    只是留给它的那一条。照 `ScrollView` 给的宽度居中的话，长页面和短页面差 7.5pt。
  - **滚动条的样式是进程起来之后才定的**：`NSScroller.preferredScrollerStyle` 一开始报 overlay，50 毫秒到 1.5 秒之间
    改成 legacy 并发 `preferredScrollerStyleDidChangeNotification`。`Scrollers` 监听它；只在排版时读一次的话，打开的
    第一个页面按没有滚动条排，之后也不会重排。
- **程序坞图标有三种**（`Preferences.DockIcon`，键是 `dockIcon`：`hidden` / `shown` / `window`；旧的布尔键
  `showDockIcon` 由 `Preferences.repair()` 搬过来）。`window` 是跟随窗口：`AppDelegate` 听 `NSWindow` 的成为 key / main、
  取消最小化和将要关闭，按 `Preferences.openWindows()` 切 `setActivationPolicy`。浮动面板和菜单栏的窗口不算，最小化的
  算；启动时等一秒再判断，免得图标先消失再回来。只有「显示」时菜单栏图标才能隐藏。自检验的是取值和旧键的迁移，
  **图标随窗口出没没有在真窗口里看过**。
- **画中画**（`PictureInPicture.swift`，设置里开，默认关）：
  - **做法**：三样东西，都不知道服务的存在。`ActivityTail` 每 0.3 秒读审计日志里新追加的行，`app_authorised`（引擎每次
    调服务之前写）和 `action` 带着 bundle id；`ListedWindow.target()` 在 `CGWindowListCopyWindowInfo` 的结果里挑这个
    应用最前面的普通窗口（对话框和 sheet 退到它所在的那个窗口，都不在屏幕上就取最大的；这一步不需要权限）；
    `CapturePlan.stream()` 开 `SCStream`，帧的 `IOSurface` 直接放进 `CALayer.contents`，不落盘。
  - **两种采法**：窗口在屏幕上时按「显示器，排除目标应用和服务以外的所有应用」采，再用 `sourceRect` 裁到窗口——菜单、
    sheet 和服务画的虚拟光标都在画面里，别的应用盖在上面的窗口不在。窗口不在屏幕上（别的空间、最小化）时按单个窗口
    采，画面里没有光标。窗口挪了、变了大小、换了一个，下一拍只更新流的配置，不重开。
  - **不能反过来写成「显示器 + 只包含这两个应用」**（`CapturePlan.Style.apps`，2026-11-29 之前就是这样）：系统把它算作
    共享这个应用，给它的每个窗口加一个小药丸（66×20pt、属于被采应用的 layer 0 窗口，只在采的时候有），正好盖住
    关闭 / 最小化 / 全屏三个按钮，**服务读到的树里这三个按钮也没了**（多出一个「窗口共享」菜单按钮）——开着画中画，
    agent 就点不到它们。排除式（`Style.display`）没有药丸，树不变；代价是首帧慢（560–660 毫秒对 47–69 毫秒，面板在
    第一次调用后 1.9 秒出现，原来 1.1–1.3 秒）。排除名单是建流时的那一份，之后才启动的应用不在里面：`CapturePlan.crowd`
    （有窗口的进程）变了就给流换一份名单，实测新应用盖上来的窗口在画面里闪一下（不到一拍）就没了。
  - **什么时候有**：目标应用不在最前面时才显示（在最前面就直接看它）；最后一条日志之后 30 秒收起；手动关掉的要等
    引擎安静满 30 秒才会再出现。浏览器工具不触发（`browser_action` 不带应用）；「记录日志」关着、CUA Console 没在运行
    都没有画面。
  - **自检和离屏图验的**：读日志（不重放历史、半行等写完、轮转后从头读）、选窗口、面板的尺寸和位置、面板的样子。
  - **采集实测过**（2026-11-27，用户给了屏幕录制权限之后；TextEdit 开着三个文稿、前台是别的应用）：
    - `--pip-probe`：首帧 90–177 毫秒，2 秒 62–63 帧。画面正好是目标窗口那一块：同一个应用叠在它上面的另一个文稿在
      画面里，前台应用盖在上面的窗口不在。
    - 经引擎点了一下之后，服务的光标窗口出现（126×126pt，layer 0），再采，光标就在画面里点击的位置。
    - 运行着的 CUA Console：`get_app_state` 之后 1 秒内面板出现（layer 3，宽 380pt，高按窗口的比例，位置是上次留下的
      那个角），最后一次调用 30 秒后收起。
    - **最小化的窗口一帧都不给**（单窗口采法，2 秒 0 帧）。所以没有帧就不显示面板：`PiP.patience`（1.5 秒）内等不到
      就收掉，`PiP.retry`（10 秒）后才再试，不拿最后一帧冒充实时画面。别的空间里的窗口没测。
    - **层叠的两个文稿**：新开的那个有九成落在后面那个更高的窗口里，按「八成在内就是对话框」被判成对话框，画面裁成了
      后面那个。现在要求几乎全部在内（0.98），自检里用的就是量到的那组坐标。
  - **用户在场又测了一轮**（2026-11-29，三次构建各授权一次；窗口位置和层级用 `CGWindowListCopyWindowInfo` 量，画面
    由用户看和探针留的帧核对）：
    - 两个引擎写的日志它都跟：Python 和 Swift 各驱动一段，面板在第一次调用后出现，最后一次调用后 30.4–30.6 秒收起。
    - 拖动、拖边缩放（380 → 576 → 300pt，高度一直按窗口比例）、位置和宽度记进偏好，都正常。
    - 「收起」之后引擎连着干了 97 秒也不再出现；安静满 30 秒后的下一次调用才回来。
    - 目标到前台 0.3 秒后面板淡出，在前台期间有调用也不出现，离开前台后的下一次调用 0.2 秒内回来。
    - **「切到这个窗口」原来点了没反应**：`NSRunningApplication.activate()` 和 `activate(from:options:)` 在发起方是
      一个有程序坞图标、又不在前台的应用时返回 `false`、什么也不动（Console 开着窗口时就是这样；没有程序坞图标的
      accessory 应用调同样的方法能成，从终端起的子进程也能成，所以命令行里复现不出来）。改走
      `NSWorkspace.openApplication`（`PiP.bringForward`），在真面板上点了两次都把 TextEdit 带到了前台。
    - 最小化：`super+m` 之后 2.4 秒面板收起。服务的 `get_app_state` 会把最小化的窗口还原（前台不变，见「后台操作」），
      所以下一次读之后面板又回来。
    - 四个同尺寸、各错开 29pt 的文稿窗口，采到的是最前面那一个整窗（0.98 那条在真采集上验过了）。
    - **一次性的 `--call` 看不到光标**：调用一结束服务就退出，它的光标窗口跟着没了。保持连接的会话（MCP、常驻进程）
      里光标窗口一直在，探针留的帧里它就在点击的位置。
    - 没测的：别的空间里的窗口；目标窗口挪动时画面跟不跟（引擎对后台窗口标题栏的 `drag` 没挪动它）。
  - **`--pip-probe DIR [BUNDLE-ID] [--frame] [--style=display|apps]`**：写 `DIR/probe.json`——有没有权限、可共享的
    窗口数，给了 bundle id 就采两秒，报帧数、首帧耗时和采集期间目标应用身上的小药丸数（`pillsMeanwhile`；`--frame`
    另存最后一帧，`--style=apps` 是旧采法，留着做对照）。要经 `open -n -W -a "CUA Console.app" --args --pip-probe …`
    启动：从 shell 直接跑，问到的是 shell 的权限。权限认的是签名，`app/build` 里那份和装到 `~/Applications` 的那份是同一个
    二进制时，给过一份另一份也有。
  - **临时签名跟着二进制变，屏幕录制权限跟着失效**（系统设置里看着还开着；源码没动的重新打包 CDHash 不变，权限还在，
    `--install` 拷过去的那份同一个签名，也有），要删掉重新加：先「−」再「+」，
    只拨开关不行——`log show --predicate 'process == "tccd"'` 里是 `Failed to match existing code requirement`。
  - **试过用自签名身份签，撤掉了**（2026-11-30 建了又删）：构建只做临时签名，仓库里没有建身份的脚本，也不认
    `CUA_SIGN_IDENTITY`。当时在临时钥匙串里量到的，留着备查：
    - `/usr/bin/openssl`（LibreSSL）出的 p12，`security import … -x` 能进；`-x` 之后私钥导不出来。
    - 自签名的身份 `find-identity -v` 不列，不带 `-v` 列出来并标 `CSSMERR_TP_NOT_TRUSTED`；`codesign` 照样能用它签，
      `--keychain <文件>` 指的钥匙串不必在搜索列表里。
    - 两个不同的二进制签出来，designated requirement 一字不差：`identifier "<bundle id>" and certificate leaf = H"<证书
      SHA-1>"`；临时签名的是 `cdhash H"…"`，换一次构建就对不上。
    - 代价：钥匙在弹框里选了「始终允许」之后，本机以用户身份运行的任何程序都能用它签，签出来的东西在权限上就是
      CUA Console。没测到的：权限是不是真的跨构建留下。
  - **终端安装（`tools/install.sh`）**（2026-11-30，拿本机 `127.0.0.1` 上的文件服务充当 Release，没连 GitHub）：
    - `curl` 下载的 zip、`ditto -x -k` 解出来的 app 没有任何扩展属性，`com.apple.quarantine` 0 处；经 `open -n -W` 启动
      没有弹框，自检全过。`spctl -a` 对这份照样是 `rejected`（临时签名）：没有隔离标记，系统就不去评估。
    - zip 带着标记（手动加的 `0083;…;Safari;`）时，`ditto -x -k` 和 `unzip` 解出来的文件都跟着带上（19 / 18 个）：
      浏览器下载的那条路绕不开 `xattr`。
    - 脚本靠 `ps -axo comm=` 判断 app 在不在运行：LaunchServices 起的 `CUAConsole` 报的就是包里的绝对路径。测试里拿
      `/bin/sleep` 充当它，要用符号链接：拷出来的系统二进制一启动就被杀（状态 137）。
    - 换掉 app 不用管常驻进程：二进制变了，`build` 对不上，它回 `stale` 自己退出。HTTP 的监听没有这一层（读代码，
      没实测），更新后还是旧的那份在跑；脚本在 `ps` 里见到它就提示再跑一次 `--install-http`。
    - 这台机器上 `mktemp -d` 不看 `TMPDIR`（给不给 `-t` 都落在系统的用户临时目录），脚本自己把 `TMPDIR` 写进模板。
    - 替换是同一个目录里的两次改名（新的先挪进目的地下的 `.cua-install.*`）：第一版从临时目录直接 `mv`，跨卷时是
      拷贝，第二步失败或被打断、放回去又失败的话，清理会把唯一一份旧 app 删掉（审查发现，用假的 `mv` 复现过）。
      现在旧的那份只在新的就位后才删，放不回去就留在原地并报出路径。
    - 没测的：真的 GitHub 地址（仓库还没有 Release）；替换 `/Applications` 里已有的一份（测试只写临时目录）。
  - **权限标识**（2026-11-30）：本 app 的屏幕录制是 `CGPreflightScreenCaptureAccess()`，授权后要重开才变。服务的两项
    查不到（见「CUA 服务」），按审计日志里最近的一条推断：`action`（`focus_app` 不算，那是本机的 `open`）或者后面没跟着
    `refused` 的 `app_authorised`（读成功了不再写别的）是「可用」；理由里带 `-10009` 的 `refused` 是「未授权」。找不到
    应用的报错会把调用方给的名字原样带回来，浏览器工具的拒绝来自扩展，这两种不算。「可用」只说明最近一次没被拒，
    说明不了两项各自有没有；服务不是由启动代理拉起时同样报 `-10009`（ARCHITECTURE.md §1），所以「未授权」的说明里带着
    「重装启动代理」。本机日志里一条 `-10009` 都没有，「未授权」那一支只在自检里见过。没给权限时服务先查权限还是先认
    应用没测，测出来是先查权限的话，可以拿一个不存在的应用名做不碰任何应用的探针。
  - **HTTP 单独一页**（2026-11-30，先叫「HTTP 接入」，同日改名）：开关、位置、令牌和登记命令都在那页，「状态」页只留
    一行状态。「说明」页那一节和别的接入方式一个样子：命令框加一句说明，说明里的「HTTP」页是个链接。
  - **外观**（2026-11-30）：偏好 `appearance`（`system` / `light` / `dark`），落到 `NSApp.appearance`，授权弹窗是同一个
    app 另起的进程，读同一个偏好。离屏出图的 `--light` / `--dark` 走的是同一个属性。
  - **切深浅色时淡过去**（2026-11-30）：应用自己改 `NSApp.appearance`，系统不像改系统设置时那样替窗口做过渡，是硬切。
    现在换之前把窗口内容画成一张图盖在最上面（`Veil`），换完 0.3 秒淡出。离屏量的（1100×1060 的窗口，两倍图）：
    画图 14–16 毫秒；从改偏好到开始淡出 60–80 毫秒，大头是整页按新外观重画；盖上去那一帧和盖之前逐像素相同；
    之后整窗亮度逐帧过去（0.97 → 0.94 → 0.87 → 0.76 → 0.61 → 0.45 → 0.24 → 0.16 → 0.12）。毛玻璃在图里是材质的纯色，
    不透明（深色下页面区一个点：`render(in:)` 0.18 的灰，`cacheDisplay` 0.145，alpha 都是 1）。外观没变（系统是深色时选「深色」）
    不盖图。离屏图里没有毛玻璃，开头那一下从毛玻璃换成纯色离屏看不到；用户在真窗口里看过（同日，装好的那份），
    说正常。
  - **分段控件和页面走散**（2026-11-30，已修）：在设置页切「侧边栏」，那个分段控件的文字和滑块收起时冲到轨道右边、
    展开时落到左边，约 0.3 秒后归位，别的控件不动。原因是它的选中项和页面宽度在同一次更新里变：控件里的叶子按
    控件自己的 `Motion.choice` 挪，页面按 `Sidebar.motion` 挪。`--motion` 的帧里复现出来，和用户截到的一样；量的是
    控件那几行里有东西偏出原位多少：修之前 16–42 pt，加 `geometryGroup()` 后 0。同时每格宽度固定成粗体字的宽度，
    选中不再让控件变宽。用户在真窗口里看过，正常。
  - **授权浮窗**（`GrantHelper.swift`，2026-11-30）：点「辅助功能设置」「屏幕录制设置」时打开系统设置，同时浮出一个不抢
    焦点的小窗，每行一个要授权的应用（服务；「状态」页和画中画那里还有本 app），整行可拖，拖出去的是应用这个文件
    （`NSURL` 写进拖拽剪贴板，自检里读回来是 `public.file-url`）。浮窗四秒内跟到系统设置窗口旁边（窗口的归属和位置
    任何进程都读得到，不要权限），系统设置退出时收起。**没测：真的拖进系统设置的列表**——引擎不操作 CUA Console，
    这一步只能人来。
  - **带标题栏的窗口排进窗口序列时会被拉回屏幕内**：面板 `setFrameOrigin(-3000, -3000)` 后 `orderBack`，读回来的位置
    是 `(0, 0)`，在屏幕角上闪了一下。自检里不排它上屏：不上屏 `NSViewRepresentable` 也建得出来，够查了。
- **页面上的字越少越好**：页面没有副标题，分区的说明最多一句，行的说明只留取值范围这类非写不可的。侧边栏的名字是
  两个字（「运行时」除外）。
- **偏好怎么验**：用参数域临时改，不动真的偏好——`CUAConsole -dockIcon hidden`，再看
  `lsappinfo info -only ApplicationType -app "$(lsappinfo find pid=<pid>)"`，隐藏是 `UIElement`、显示是 `Foreground`。
  运行中切换、菜单栏图标的显隐没有办法离屏核对。
- **拒绝是端到端验过的**：`open` 模式、白名单里写上它的 bundle id 和名字，对运行中的 app 分别按 bundle id、名字、路径调
  `get_app_state` / `focus_app` / `click`，全部回 `never drives it`，前台没变。`focus_app` 的 `open -b` 排在授权之后。
- **真窗口由用户看过一轮**（2026-11-29，`open -n -a … --env CUA_MCP_STATE_DIR=… --env CUA_MCP_POLICY=…` 指到一份
  假配置）：状态、策略、审批、运行时（含联网读发布源的版本列表）、说明各页和侧边栏收放都正常；改模式、加名单条目、
  撤销两条审批之后，临时目录里的策略、`approvals.json` 和审计（`policy_written`、两条 `approval_revoked`）都对得上，
  真实的策略、审批、`bin/codex`、LaunchAgent、运行时目录的 mtime 没变。运行时页的替换 / 下载按钮没点。
- **没法用截图或 Computer Use 看它的界面**：这个 shell 没有屏幕录制权限，引擎又拒绝操作它。`--snapshot` 是离屏画的：
  `NSHostingView` 放进屏幕外的 `NSWindow`，用 `layer.render(in:)` 画进位图（`cacheDisplay(in:to:)` 不行：按钮、分段
  控件和大部分文字画不出来）。图里没有 sheet、确认框和毛玻璃，真窗口里的这些没有图可以核对。窗口左上角的三个按钮
  是画上去的替身（`WindowButtonsStandIn`，圆心在 15 / 34 / 53pt、高 13.5pt，从真窗口的截图里量的），只为了看它们
  旁边的东西摆得对不对。
  `--motion` 抓到的帧同理：只能说明动画在跑（`md5 -q fold-*.png | sort -u | wc -l`，前 400 毫秒十四五帧各不相同）。
  帧里各部分的相对位置是可信的（分段控件走散就是在帧里复现的），毛玻璃和帧率不是。帧里按不到按钮：离屏窗口里
  `NSHostingView` 的无障碍子元素是 0 个（没有辅助客户端连着），所以靠改偏好触发，菜单和 ⌃⌘S 走的也是偏好；
  `onChange` 不为初值触发，窗口挂上之前改的偏好要自己应用一次。
- **动画**（2026-11-29）：时长和曲线都在 `Theme.swift` 的 `Motion` 里。翻页是旧页 0.09 秒淡出、新页等 0.05 秒再用 0.2 秒
  淡入并上移 8pt；侧边栏的选中底用 `matchedGeometryEffect` 滑过去，分段控件的滑块按选中那格在控件里的位置画；保存条从页面底下升上来，保存成功后
  换成「已保存」停 1.5 秒再落回去；名单的行增删淡入淡出。减弱动态效果打开时只淡入、不移动。`--motion` 抓到的帧里
  翻页约 110 毫秒前还是旧页（新页面在搭），165 毫秒旧页淡完，270 毫秒新页到位；保存条 0.3 秒到位。真窗口里没人看过。
- **两种授权弹窗一个版式**：以前网站的图标是 44pt 的整块底、应用图标自带留白，看着大一号，副标题一个是等宽的 bundle id、
  一个是一句话。现在图标都在 44pt 的框里（底板 36pt，等于应用图标的底板），标题都是「AI 想操作 / 读取「名字」」，
  第二行是等宽的「应用 · bundle id」或「网站 · 域名」，第三行一句话说能做什么。只改了画法，协议没动。
- **画中画的阴影**：面板从不成为 key 窗口，系统只给它「后台窗口」那一档阴影——照面板的配置开一个窗口量过，窗口外 3pt 处
  不透明度 0.11。现在另开一个不收点击的子窗口（`PiPShade`，比面板四周各大 44pt）画一层：黑色 0.34、模糊 15、下移 7，
  面板轮廓以内挖空。`--pip-look` 在真面板上量到：窗口外 6pt 处下 0.18、左右 0.12、上 0.07，面板底下 0；子窗口紧贴在面板
  下面一层，改大小、挪位置后仍是面板四周各 44pt，收起时一起消失、再出现时一起回来。
- **自己的窗口不用权限就能读回来**：`CGWindowListCreateImage` 对本进程的窗口不要屏幕录制权限（macOS 27.2）。SDK 里已经
  没有这个函数，按名字 `dlsym` 取；别的进程的窗口照样要权限。`--pip-look` 靠它，哪天系统里也没了，`look.json` 会说。
- **离屏出图里没有画中画的阴影**：`--snapshot` 那种画法不画带 `mask` 的层（试过，白底上什么都没有），所以 `pip.png`
  只有面板。阴影看 `--pip-look` 的 `look.png`。
- **视图的 backing layer 留不住 `mask`**：阴影层直接当 `makeBackingLayer()` 的返回值时，读回来的阴影是整块（面板底下
  0.34），放到一个普通根层下面当子层才挖空。
- **授权弹窗的真窗口**：`dialog.console_answer(<CUAConsole>, subject, timeout=3)`，3 秒后它自己回 `timeout`。
- **样式**：颜色只取 `Theme.swift` 里深浅两套的值；不用系统的 `Table`、弹出式 `Picker`、`Toggle` 和带边框的按钮。
  主窗口是 `.hiddenTitleBar` 加自己画的 `Sidebar`，不是 `NavigationSplitView`。
- **工程形态**：Swift 包（`swift-tools-version: 5.10`，Swift 5 语言模式），最低 macOS 14，没有 Xcode 工程；`.app` 由
  `tools/build-app.sh` 拼出来并临时签名。`Info.plist` 的 bundle id、`Store.bundleID`、`config.CONSOLE_BUNDLE_ID` 三处
  必须一致。`open -g` 启动不抢前台。

## 状态目录

- **所有东西在一个目录里**：`~/.codex-computer-use/`（`config.HOME_DIR`，也是 `VENDOR_HOME`）。顶层是 `policy.json`、
  `approvals.json`、`audit.jsonl`、`screenshots/`、三份日志、`bin/codex` 和常驻进程的 socket / 锁，`vendor/macos`
  （和 `vendor/macos.previous`）是运行时。选它而不是 `~/.config/codex-computer-use` 或
  `~/Library/Application Support/…`：运行时本来就在这里，不用挪签了名的服务包（launchd 的路径、TCC 都不受影响）；
  两百兆 OpenAI 的二进制不该进会被同步和提交的 `~/.config`；路径短、不含空格（unix socket 上限 103 字节）。
  `appserver_shim.trace_path()` 里写死了同一个默认值（替身不导入本项目的模块），改位置时两处一起改。
- 早先版本的 `~/.config/codex-computer-use` 不再自动搬过来（迁移代码已删）。还留着这个目录的机器，把里面的
  `policy.json` 手动挪进 `~/.codex-computer-use/` 就行。
- CLI 把截图落到 `<state>/screenshots`，只留最近 `screenshots_keep` 张（默认 50，`0` 不清理）。清理只认自己起的名字
  （`YYYYMMDD-HHMMSS-mmm-<tool>.<ext>`，`server._prune_screenshots()`；早先的版本没有毫秒段，同样认），用户放进去的
  其他文件不删；MCP 不落盘。文件名要到毫秒是因为经常驻进程一秒能跑好几次调用，只到秒时后一张会覆盖前一张。
- 常驻进程的 `daemon.sock` / `daemon.lock` / `daemon.log`（stderr，超过 256 KB 滚到 `.1`）也在这里。
- `audit.jsonl` 超过 `config.AUDIT_MAX_BYTES`（1 MB）滚到 `.1`，只留一代；轮转失败也照常追加。

## 运行时分发

- **只在一个地方找**：`~/.codex-computer-use/vendor/macos`（`config.vendor_search_paths()`）。仓库里的 `vendor/macos`、
  `CUA_VENDOR_DIR(S)`、就地用已装 Codex.app 里的组件，这三条路都删了；没有运行时就报缺失并提示 `--fetch-vendor` /
  `--install-vendor`（后者仍然从本机的 Codex.app 拷，`CODEX_APP_PATH` 可以指定是哪个）。

- Sparkle feed `persistent.oaistatic.com/codex-app-prod/appcast.xml`，归档名 `ChatGPT-darwin-<arch>-<version>.zip`，
  内含 `ChatGPT.app`（bundle id 却是 `com.openai.codex`）。`sparkle:edSignature` 是对**归档字节**的 Ed25519 签名，
  用 app 内嵌 `SUPublicEDKey` 验证（LibreSSL 不含 Ed25519，`lib/vendor_fetch.py` 自带实现）。
- 易错点：官网的 `sidekick/public/ChatGPT.dmg` 是 **ChatGPT** 应用（`com.openai.chat`），不含 `cua_node`；feed 只发布 arm64。
- **feed 只留近期构建**：2026-11-27 实测 arm64 有 10 个（26.727 – 26.1120，归档 488–797 MB），原先的基线
  26.924.22138 已不在其中。当天把最新的 26.1120.50957 真下载装了一遍并加进 `VERIFIED_VERSIONS`：632 MB，Ed25519 和
  四个组件的代码签名都过，旧的一份留成 `macos.previous`，冒烟全过（含 `--type`、`--browser`、`--console`）。
  feed 上其余的版本没跑过。等这一版也被挤出 feed，不带参数的 `--fetch-vendor` 又会以
  `none of the verified versions … are still published` 结束，到时照 AGENTS.md §3 再验一版。
- **Codex 版本和服务版本对不上号**：Codex 26.924.22138 带的服务是 26.923.1001242，26.1120.50957 带的是
  26.1119.1002056。
- **替换留一份**：`vendor_fetch.stage_tree()` 先把新运行时拷到 `<目标>.staging`，验签通过后才由 `commit_tree()` 原子换进目标目录、
  把原来完整的运行时移到 `<目标>.previous`（只留一代）；任意一步失败都只清掉暂存目录，不碰在用运行时和 `.previous`，也不留下半成品。
  `--restore-vendor [DIR]` 先对 `.previous` 验签再由 `restore_previous()` 把两份完整的运行时对调，再执行一次又调回来，
  所以 `--fetch-vendor` 和 `--install-vendor` 都能撤销。换的是在用的那棵树时，`server._runtime_replaced()` 停掉常驻进程并
  `guard.retire_running()`（SIGTERM 服务；Codex 桌面版在运行时不动它的服务），下一次调用经 launchd 起新的。
  服务包自己的版本号（`CFBundleShortVersionString`，如 26.923.1001242）和 Codex 的版本号不是一套，对不上；想知道一棵树
  来自哪个 Codex 版本只能看 `provenance.json`，手工拷贝或 `--install-vendor` 装的没有这个文件。

## Swift 引擎

`app/Sources/CUAEngine`，命令 `cua`。阶段划分在 ARCHITECTURE.md §10；先是第一阶段做完时量到的。

- **服务接受原生父进程起的 `node_repl`**：`cua` 用 `Process` 起运行时里的 `node_repl`、注入同一份 `bridge.js`，
  `ping` 回 `serverApiVersion: CodexComputerUseIPC-5`，`ListApps` / `AppPolicy` / `GetSkyshot` 都通。校验的是连 socket 的那个
  进程（`node_repl`）的签名，父进程是谁不管。`cua` 自己不签名、不带 entitlement。
- **Swift 替身能替 Python 替身**：`<state>/bin/codex` 写成 `exec <cua 的路径> "$@"`，服务起它的 `app-server`，踪迹里是
  `initialize` / `getAuthStatus` / `configRequirements/read` / `config/read`，随后 `ListApps` 成功。一次 `--preflight` 的踪迹里
  有三个 pid：服务起了不止一个替身进程。
- **两个引擎读到的一样**：同一个 TextEdit 文稿（`disable_diff`），`get_app_state` 的文本逐字相同（767 字符，含值里的换行
  转成 `\n`）；`--screenshots image` 落盘的都是 JPEG、同样大小；不在名单上的 app、管理界面（按路径指名、策略全开）被拒的
  措辞相同，审计行格式相同；`list_apps` 除了使用计数完全相同。
- **耗时没差别**：一次性 `get_app_state` 隔 2 秒各跑三次，Swift 0.70–0.89 s，Python 0.77–0.82 s；连着调用都是 1.6–1.9 s
  （launchd 那一秒节流）。时间花在起服务和 `node_repl` 上，解释器启动那几十毫秒看不出来。
- **收到 SIGTERM**：调用途中发信号，退出码 143，`node_repl` 不留。
- **写同一个 LaunchAgent 要字节相同**：`Guard.agentPlistText()` 手写 XML（键排序、制表符缩进），和 `plistlib.dumps` 的
  输出逐字节相同，安装时按解析后的内容比。状态目录写成 `…//state/` 这样的也一样（一开始不一样，见 AGENTS §4）。
- **没有运行时也能自检**：空的 `HOME`、`/usr/bin/python3`（3.9.6）下 `cua --selftest` 和 `smoke.py --offline --native` 全过，
  CI 上那一步就是这两条。
- **launchd 起不来服务时不自己 spawn**：Python 引擎会退回 `_spawn_directly()`（服务能起，但权限记在宿主头上，动作全被拒）；
  Swift 引擎直接报 launchctl 给的原因。
- **没测的**：被沙箱套住时 `node_repl` 的最小环境回退（逻辑搬了，只测了环境怎么拼）；
  服务够不到 app-server 时的自愈（`heal()`）；`http(s)` 的截图地址（Python 会去取，Swift 只认 `file://` 和 `data:`，
  服务实际给的一直是 `file://`）。

第二阶段（授权弹窗、其余 app 工具、MCP stdio、常驻进程）做完时量到的：

- **同一套端到端检查，Swift 引擎也全过**：`smoke.py --state/--paste/--type com.apple.TextEdit --native`（拼音输入法下，
  TextEdit 在后台）。Swift 的 MCP 会话读状态、粘贴、`type_text`（纯字母数字走按键，标点 / 中文 / emoji 走粘贴，
  `verified` 为真，换行两种送法）、`frontmost_window`、策略文件改了跟着变、收到 SIGTERM 退出码 143。两个引擎先后
  打进同一个文稿的内容逐行相同。
- **其余动作各经真实服务跑过一遍，两边结果相同**：`select_text`（读回 `Selected text` 是选中的词）和光标定位、
  `set_value`（`verified` 为真）、按编号 `click`、`scroll`、`perform_secondary_action`（`Raise`）、按截图坐标 `click` 和
  `drag`（拖过一个词，读回选中的就是它；窗口在后台也选得上）。服务自己的报错原样透出，两边一字不差
  （`-10005: 99999 is an invalid element ID`）。后台双击选不中词，两边一样（见「后台操作」）。`focus_app` 两个引擎
  都用 `lsappinfo` 核对过：前台从 iTerm2 换成 TextEdit，`focused: true`。
- **离线对照**（`--offline --native`，不碰服务）：对着同一份假服务回复跑 11 组场景——每个工具的正常和出错参数、
  输入法、补开会话、粘贴回落到按键、读不到状态、拒绝站点、服务端 forbidden / denied、名单、`screen_deny`——两边
  发出的请求、回答（按 JSON 解析后比）、审计记录全部相同。工具目录除 7 个 `browser_*` 外逐字相同；弹窗的标题、按钮、
  正文中英文各 20 组相同；往策略文件加一项，写出的文件逐字节相同，拒绝的也是同一批；一整段 MCP 会话 10 个应答相同。
- **经常驻进程的调用快了**：`--call list_apps`，Swift 0.02 s，Python 0.10–0.12 s，差的是解释器启动；头一次都要起服务
  （0.7–1.7 s）。一次一个进程的没差别：0.70 s，连着调 1.67–1.73 s。
- **两边的常驻进程互相让位**：同一个 `daemon.sock`、同一套行协议，构建摘要不同，所以对方的调用者一律得到
  `{"refused": "stale"}`，自己退出；调用者等它走了再起自己的。Swift → Python → Swift 来回切，每次调用都成功、
  pid 都换了。
- **两个引擎找的是同一个弹窗**：`--status` 的 `approvalDialog` 都是 `~/Applications/CUA Console.app` 里的 `CUAConsole`。
- **有意不一样的**：工具回答里 JSON 的键按字母序（Python 按写入顺序），调用方本来就按 JSON 解析；MCP 出错的应答里
  没有 `data.traceback`；策略文件里数字的写法原样保留（Python 会把 `1.50` 写成 `1.5`）；`approvals.json` 写不进去时
  不让这次调用失败，批准只在本进程有效（Python 会抛 `OSError`）。
- **没测的**：真的弹窗——测试不许弹，两条路（CUA Console 画、`osascript` 画）都只测到假 console 和换掉的闭包为止，
  四种回答、乱答、崩溃、超时、锁、回落、写名单都在 `cua --selftest` 里；ABC 键盘下的 `type_text`（这次是拼音，
  标点走按键那条路只在离线对照里走过）；Swift 的 MCP 服务还没被真的宿主接过（没登记，见不变量 7）。
- **冒烟里一个偶发的 120 秒超时是测试自己的毛病**：`--debug-dump policy` 没有输入时继承了测试进程的 stdin，命令前面
  带 heredoc 的 shell 里它读不到结尾。现在没东西可发就给空的 stdin（AGENTS §4）。

第三阶段（浏览器、运行时、`--manage`、CUA Console 改调库）做完时量到的：

- **三套检查**：`cua --selftest` 371 项；`smoke.py --offline --native` 207 项，`/usr/bin/python3`（3.9.6）和 3.14.9 各一遍；
  `smoke.py --state com.apple.TextEdit --screenshots image --native` 经真实服务 296 项（TextEdit 在后台）。
- **Python 自己后来改了读法的两例只在 3.9 上比**（`smoke.py` 的 `PYTHON_39`）：base64 填充后面还有数据（3.9 丢掉后面的，
  3.14 报错）、代理对后面没收尾的 JSON 字符串报哪条错。Swift 照 3.9。站点判定不再依赖解释器版本。
- **`JSONSerialization` 会吃掉字符串开头的 U+FEFF**：`["\ufeffhttps://a.example/"]` 读出来没有那个字符，两个引擎对同一个
  URL 的判定就不一样。`JSON.parse` 改走 `Py.loads`（按标量读）。量过：8 MB 的字符串 0.14 s 对 0.14 s，6 万个节点的树
  0.77 s 对 0.67 s。
- **Swift 的 `String` 不是 Python 的 `str`**：`==`、`hasPrefix`、`contains` 按字素和规范等价算，`"browser:\u0301read:x"`
  不以 `browser:` 开头，名单里的 `é` 匹配得上 `e` 加组合符；`lowercased()` 把 `ΟΔΟΣ` 写成 `οδοσ`（Python 是 `οδος`）。
  判定路径上的比对都换成了 `PythonText` 按标量的那套。
- **主机名里可以有 `*`**：Chromium 认 `https://*.x.example/`，通配 DNS 记录也会应答这个字面名字。照常拿它去比名单，
  但不询问、不批准、不记住：ask 模式下点「始终允许」会把 `*` 写进名单（复现过，用的假弹窗脚本）。
- **CUA Console 自己的进程里不写替身**：`Guard.standIn` 只有 `cua` 设；没设时 `shimDir()` 只报已有的，装 LaunchAgent、
  起服务的函数直接拒绝。预先放一个内容不同的 `<state>/bin/codex` 跑 `CUAConsole --selftest`，字节和时间戳都没变。
- **换入是两次改名**：进程死在中间，在用的运行时留在 `<目标>.swap`。下次运行先看：原位空着、留下的那份是完整的就放回去，
  否则才删（`recover_interrupted`）。`vendor_dir()` 只认四样齐全的树。
- **浏览器对着真的扩展 host 测过**（隔离的 ego lite，见「浏览器扩展 host」）：两个引擎经 MCP 和 `--call` 的 23 + 5 步逐字段
  一致；测出上面 `networkPolicy` 那条，两边同改。
- **运行时用真归档走过整条流程**：`--debug-dump vendor-feed` 喂一条 `file://` 的发布源，复用 `$TMPDIR` 里缓存的 632 MB
  归档（不下载），目标在临时目录。验签、提取、codesign / Team ID、暂存、换入、写来源，Swift 3.2 秒、Python 2.2 秒，
  两棵树逐字节一致（249 项，175 个文件，权限和链接相同），和在用的那份也一致（那份只多一个 Finder 的 `.DS_Store`）。
  同一棵临时树上又过了：不带 `--force` 拒绝、带了就换入并留 `.previous`、两边的 `--restore-vendor` 换回、模拟死在两次改名
  之间（只剩 `.swap`）后 `--restore-vendor` 先放回再换、两边的 `--install-vendor` 从在用的那份拷。在用的运行时和
  LaunchAgent 前后没动。
- **改了 JSON 读法之后经真实服务重跑过**：`--state --paste --type --native` 在拼音和 ABC 下各 344 项全过（ABC 下 ASCII、
  标点、换行走按键，中文、emoji 走粘贴），`live.py` 的动作工具两边一致。
- **`--remove-agent` 真跑过**（2026-11-29，两个引擎各一次，跑完都装回）：退出码 0、`LaunchAgent removed`，plist 删掉，
  `launchctl print` 查不到 job，服务进程退出；再跑一次还是 0。之后任何一次调用都会把它装回来。
- **会话开着时服务没了，原来不会恢复**（两个引擎一样，Python 引擎一直如此）：一个 MCP 会话连着服务，另一个进程
  `--remove-agent`，会话之后每次应用类调用都报 `could not resolve app …: cua connect failed: connect ECONNREFUSED`——
  socket 文件还在、没人听，`node_repl` 也还活着，而解析目标应用的请求没走「断线就重建桥接再试一次」那条路（只有
  `call()` 走）。现在两边都收进 `request()`：复测时会话的下一次调用记一条 `transport failure, restarting bridge`，
  把 LaunchAgent 装回、服务拉起，照常返回。冒烟两条对照场景（断一次接着干；一直断就问两次后按原话拒绝）。
- **Claude Code 当宿主跑过**（2026-11-29，Claude Code 2.1.332，`claude -p … --model haiku --mcp-config <临时文件>
  --strict-mcp-config --tools "" --allowedTools mcp__cua__… --no-session-persistence`，配置里 `command` 指 `cua`、`env`
  给临时的状态目录和策略；`~/.claude.json` 里没多出键、项目或 MCP 登记）：服务器 `connected`，列出 21 个工具；
  `computer_use_status` 和 `get_app_state` 都调通，后者回文字和图片两个块，模型从截图里读出了文稿最后一行；不在名单里
  的应用回 `is_error: true` 和拒绝的原话，审计各有一条（`app_authorised`、`refused`），那个应用没被启动。
- **没测的**：真的从网上下载运行时。

第四阶段（删 Python 引擎、启动脚本、HTTP 传输）做完时量到的：

- **Python 引擎的回答录成了基准**：`tests/reference/` 22 个 JSON、16738 个叶子值，约 1.1 MB。删引擎之前在 3.9 下重录一遍，
  逐字节相同（没有随运行变的东西漏进去）。3.9 和 3.14 录出来差 5 个输入：`{"a": 1,}` 和 `[1,]` 的报错措辞（3.13 起）、
  代理对后面没收尾的字符串（3.10 起）、填充后面还有数据的 base64（3.14 拒绝）。记录按 3.9。
- **回放确实在看它录的东西**：随机改一个叶子值再回放，改了 175 处，175 处都红；反过来改引擎六处（措辞、顺序、默认值），
  红 35 项。删掉 Python 之后又抽了一轮（见下）。
- **只属于 Python 的 43 项检查删之前逐项对过**：每项在 `cua --selftest` 或回放里有对应的，19 处单行变异都能让对应的那项红。
  对出一个盲点：「不落盘的始终允许」那项，策略文件里碰巧已经有同一个 app，守卫去掉了也不红。补了三项、收紧两项。
- **启动脚本**（`skill/…/bin/cua`，POSIX sh）：`$CUA_BIN`（设了但不能执行就报错退出 127，不往下找）→ 自己所在的 app 包 →
  `~/Applications` → `/Applications`，找到就 `exec`。`sh`、`dash`、`bash`、`zsh` 下一样。`exec` 之后引擎就是宿主起的那个进程
  （pid 相同），信号直接到引擎。交付时有一个毛病：`CUA_BIN=mycua` 不带斜杠时，检查的是当前目录的文件，`exec` 却按 `PATH`
  去找——实测跑到了 `PATH` 上另一个同名程序，`CUA_BIN=-n` 被当成 `exec` 的选项。现在不带斜杠的一律当成 `./名字`。
  给脚本本身建符号链接（不是给目录）时它认不出自己在包里，会落到 `~/Applications` 那份。
- **`Config.entry` 是解析过符号链接的路径**，按 Foundation 的规矩去掉开头的 `/private`（`/private/var/…` 报成 `/var/…`）。
  经启动脚本起的引擎，LaunchAgent 和 `<state>/bin/codex` 里写的都是二进制本身，不是脚本。
- **包里的引擎和构建目录里的有两处不一样**：路径带空格，`<state>/bin/codex` 里是 `exec '…/CUA Console.app/Contents/MacOS/cua' "$@"`；
  弹窗先找自己所在的包。回放两种都认（包里的那份 `--no-http` 187 项全过），CI 测的是包里的。
- **回放原来会碰真实的审批锁**：锁在 `~/Library/Caches/codex-computer-use/approval.lock`，回放只换了状态目录、`HOME` 是真的，
  引擎每「询问」一次就占一下真锁。那一刻本机别的引擎一律回「有弹窗在等用户」；真弹窗开着时回放也红；三个 smoke 并排跑，
  每轮每个都红一到两项。回放换成自己的 `HOME` 之后并排四轮全过，真实的锁目录的修改时间没再变。
- **`pgrep -f <原文>` 会找到另一个正问同一句话的 `pgrep`**：两份状态报告同时跑，`codexAppRunning` 是真、`servicePids` 里多一个
  pid。前者让 `heal()` 和 `restartService()` 拒绝动服务，后者让 `stopService()` 去杀那个 `pgrep`。匹配式现在逐字转义、
  第一个字符放进方括号（`Guard.processPattern`），自检里起一个命令行带着这个匹配式的进程，确认找不到它。
- **删掉 Python 之后回放还在看基准**：再抽 88 处改动（每个文件 4 处），88 处都红。
- **秒数太大会崩**：`CUA_HTTP_IDLE=1e300` 在 `Int(seconds)` 上 SIGTRAP，`CUA_DAEMON_IDLE` 早就一样。现在夹到 10⁹ 秒。
- **离线检查**：`smoke.py --offline` 250 项，含 HTTP 的 44 项（`http_transport.py --wide` 再多 5 项）、安装脚本的 15 项；
  `cua --selftest` 543 项；`CUAConsole --selftest` 在空的 `HOME` 下 79 项。224 项的时候量过一遍 23 秒，之后没再量。
- **只剩一个引擎之后经真实服务跑过**（2026-11-29，拼音输入法，TextEdit 在后台、临时文稿）：构建目录里的 `cua`
  `smoke.py --state --paste --type com.apple.TextEdit` 302 项全过；包里的那份 `--state` 243 项全过，服务按带引号的
  `<state>/bin/codex` 找到了路径带空格的 `cua`。
- **装好的那份走过一遍**（2026-11-29）：`build-app.sh --install` 之后，经技能目录的启动脚本（`~/.claude/skills/…/bin/cua`）在默认
  状态目录 `--preflight` 通过，`approvalDialog` 是装好的 `CUAConsole`，启动代理的 plist 和换引擎之前逐字节相同。
- **`open` 把自己的环境整个交给它启动的应用**（2026-11-29，一个只写出变量名的无界面小应用）：从 Claude Code 里起的
  `open -g -n Probe.app`，应用里看得到 `CLAUDE_CODE_SESSION_ID`、`CLAUDE_CODE_MESSAGING_TOKEN`、`ANTHROPIC_*`、`NVM_*`
  等七十来个变量。给 `open` 只留 `HOME` `USER` `LOGNAME` `TMPDIR` 和系统的 `PATH`，应用拿到的就是这五个加 LaunchServices
  自己补的（`SHELL`、`SSH_AUTH_SOCK`、`XPC_*`、`__CFBundleIdentifier`、`__CF_USER_TEXT_ENCODING`、`COMMAND_MODE`）。
  `focus_app` 现在这样调（`Shell.plainEnvironment`）；`open -b` 找不到没登记过的应用，所以经真服务的那一遍没跑成，
  靠的是上面这次直接量和自检里的接缝。
- **服务自己启动的应用带着服务的环境**（同一个小应用，对它调 `get_app_state`）：变量有 `CODEX_HOME`、
  `CUA_MCP_STATE_DIR`，`PATH` 是 `<state>/bin:/usr/bin:/bin:/usr/sbin:/sbin`，放替身 `codex` 的目录排在最前。服务把
  一个终端或编辑器拉起来的话，里面的 `PATH` 就从这个开始（登录 shell 自己的配置通常会再往前加）。没处理：服务靠这个
  `PATH` 找替身。
- **失败提示和按词读树**（2026-11-29）：服务或去服务路上的失败，出路量过的在报错后面加 `Hint:` / `Next:`
  （`Hints.table`，9 行）；解析目标失败原来算拒绝，现在算运行时错误（是找不到，不是不许），所以也带得上。
  `get_app_state` 的 `query` / `max_elements` 在引擎里筛：拿一份另写的 Python 实现对了 6000 棵随机树，逐字一致。
  经真实服务：提示见过（`Invalid app:` 那条）；`query` 在一份临时文稿的 TextEdit 上跑过（自己在后台起的，19 个节点）：
  文件名筛出 3 个，大写的词照样匹配，没匹配的只剩表头和说明行，`max_elements: 5` 给 5 个加一行说明。大树上没量过省多少。
- **第一次在 GitHub 上跑 `ci.yml`**（2026-11-30）：栽在三处「只在这台机器上成立」的地方，引擎本身没问题
  （`cua --selftest` 543 项在 runner 上第一次就全过）。
  - **编译器**：`macos-15` 镜像默认 Xcode 16.4，`Array + Array + ArraySlice` 它推不出类型，本机的 Xcode 27.0（Swift 6.4）
    可以。镜像里有的：`macos-15` 是 16.0–16.4 和 26.0–26.3，`macos-26` 是 26.0–26.6，`xcode-27`（macOS 27.0.1）是
    27.0 / 27.1（默认）/ 27.2。两个工作流改用 `xcode-27`，`DEVELOPER_DIR` 指到 27.0，日志里的构建号 27A266a 和本机一样。
    源码里没有 `#available`：用到的接口都不晚于 macOS 14。
  - **主机名**：替身发给服务的 `remoteControl/status/changed` 带 `serverName`，基准里录的是本机的名字。换成占位符
    `{{NODE}}`。
  - **时区**：没写时区的日期（还有 `-0000` 和认不出的时区名）两个引擎都按本地时间算，基准是东八区录的，UTC 的
    runner 上差 28800 秒。回放时 `TZ` 固定成 `Asia/Shanghai`；本机用 `TZ=UTC`、`America/Los_Angeles` 复测，250 项全过。
  - 修完后 runner 上全过（PR #1，`xcode-27`，`/usr/bin/python3` 3.9.6）：引擎自检 543、离线冒烟 250、界面自检 79、
    验签名、打包。runner 的系统语言是英文、时区是 UTC；推之前在本机按 `-AppleLanguages '(en)'` 和 `TZ=UTC` 先跑过一遍。
- **没测的**：GitHub 上的 `release.yml`（本机照它的步骤跑过：包里的 `cua` 自检、回放、界面自检、验签名、
  拿打好的 zip 走安装脚本）；
  ABC 键盘下的 `type_text` 这次没重跑。

## HTTP 传输

`cua --http`（`HTTP.swift`、`HTTPServer.swift`）。stdio 仍是默认，HTTP 要自己打开。

- **形状**：`POST http://127.0.0.1:<端口>/mcp`（默认 47318；`--port` 先于 `CUA_HTTP_PORT`），一个连接一个请求。有 `method` 和 `id`
  的回 200 和一个 JSON；通知和应答回 202、没有内容；不发 SSE，不发会话 id。和 stdio 走同一份分发（`MCP.dispatch`）：
  `initialize` / `tools/list` / `ping` / 不认识的方法，两边的应答逐字相同（实测）。
- **进门的顺序**，先坏的那条定结果：头部 ≤ 16384 字节、≤ 64 行（431）→ 请求行、只认 CRLF、没有控制字符（400；别的
  `HTTP/d.d` 是 505）→ 头的写法、不许折行（400）→ `Host` 恰好一个（400），等于 `127.0.0.1:<端口>`（403）→ 没有
  `Origin`，值是什么都不行（403）→ `Authorization: Bearer <令牌>` 恰好一个（401）→ 路径是 `/mcp`（404）→ `POST`（405）→
  没有 `Transfer-Encoding`（400）→ `Content-Length` 有（411）、恰好一个、1–9 位数字（400）、≤ 8 MiB（413）→
  `Content-Type: application/json`（415）→ 内容是 UTF-8 的 JSON（400，`-32700`）→ 是个对象（400，`-32600`）→
  `MCP-Protocol-Version` 有的话是认识的（400）。每个应答都带 `Connection: close`、`Cache-Control: no-store`、
  `X-Content-Type-Options: nosniff`，从不带 `Access-Control-*`，请求里的东西一个字不回显。
- **`localhost` 不认**：服务只绑 IPv4。它开着时别的进程照样绑得上 `[::1]` 的同一个端口（实测），按 `localhost` 连的客户端
  先连 `::1`，令牌在请求头里，就这样给了出去。所以 `Host` 只认 `127.0.0.1:<端口>`：`localhost` 的网址压根用不了，没人会留着。
- **令牌**：`<state>/http-token`，32 字节随机数写成 64 位小写十六进制，用 `O_EXCL | O_NOFOLLOW`、0600 建。已有的文件必须是
  普通文件、属主是自己、组和其他人一位权限都没有、内容恰好 64 位，否则不启动（符号链接、0640、0644、多一行、大写、FIFO
  都实测被拒；报错只说路径和毛病）。比较是定长的 64 字节。`--install-http` 沿用已有的令牌，只有 `--remove-http` 删它，
  换令牌就是先删再装。
- **日志**：`http.log` 里只有监听、停止和引擎自己的行，每行压成一行、最多 300 个字符（引擎的行里可能有调用方写的 app 名）。
  处理出错时不记方法名：一开始记了，拿着令牌的客户端就能往日志里写任意多行（实测，已改）。
- **拒绝进审计**：第一次立刻写一行，之后每 10 分钟最多一行，`{"event": "http_refused", "counts": {原因: 次数}}`，停止时把
  没写的写掉。被拒不需要令牌，本机谁都能触发；按原因每分钟一行的话，一天就能把只留 1 MB 的审计滚掉、把工具调用挤出去。
- **并发**：最多 16 个连接，第 17 个直接关掉；10 秒内交不完请求的关掉、不回；到引擎的请求一次一个、按到达的先后，最多 8 个
  等着，再来回 503 和 `Retry-After: 1`。等过的请求轮到时对方已经断开就不执行：宿主等不及会重发，不然同一下点两次。
  应答 30 秒写不动就放弃这个连接。空闲 `CUA_HTTP_IDLE` 秒（默认 600，0 是不放）后放掉桥和浏览器连接，继续监听。
- **大请求**：8 MiB 的 JSON 一开始要解 90 秒（`Py.decodeUTF8` 逐个序列拼字符串），改成先整段校验再一次解码后不到 0.01 秒。
  嵌套 900 层以上回 400，不崩。16 个并发的 8 MiB 请求时内存到过约 900 MB，随后回落。
- **信号**：SIGTERM 退出码 143，SIGINT 130，端口立刻放开。
- **和 stdio 不一样的地方**：没有 `id` 的 `tools/call`，stdio 执行、不回，HTTP 回 202、不执行；`method` 是空串或不是字符串，
  stdio 跳过，HTTP 回 400；`NaN` / `Infinity` 和开头的 BOM，HTTP 当解析错误。
- **Claude Code 怎么登记**（2.1.332 的 `claude mcp add --help`）：
  `claude mcp add --transport http --scope user codex-computer-use http://127.0.0.1:47318/mcp --header "Authorization: Bearer $(cat ~/.codex-computer-use/http-token)"`。
  令牌由 shell 展开后存进客户端的配置，多一份明文。
- **一个测试文件名**：`tests/http.py` 会在跑 `tests/smoke.py` 时顶掉标准库的 `http` 包（`tests/` 在 `sys.path` 最前），所以叫
  `tests/http_transport.py`。
- **真装过**（2026-11-29，包里的 `cua`，临时状态目录，随机的空闲端口）：`--install-http` 之后 0.2–1.0 秒 launchd 起好、端口在听；
  plist 里是 `cua --http --port N` 和转进去的 `CUA_MCP_STATE_DIR` / `CUA_MCP_POLICY`，plist、进程参数、进程环境、`--http-status`、
  `http.log`、审计里都没有令牌。launchd 给的环境只有它自己那几个变量，`list_apps`、`get_app_state`（TextEdit）照样经服务读回来，
  管理界面按路径指名照样回 `never drives it`。没带令牌、令牌不对、`Host: localhost`、带 `Origin`、`GET` 分别是
  401 / 401 / 403 / 403 / 405，审计里合成一行 `http_refused`。
- **Claude Code 经 HTTP 当宿主跑过**（2.1.332，`claude -p … --mcp-config <临时文件> --strict-mcp-config`，配置里是
  `{"type": "http", "url": …, "headers": {"Authorization": "Bearer …"}}`）：调通 `computer_use_status`，`~/.claude.json` 里没多出登记。
- **`bootout` 回来时 job 还没走完**：`--remove-http` 一返回，`launchctl print` 还查得到它；紧接着 `--install-http`，
  `bootstrap` 报 `Bootstrap failed: 5: Input/output error`（三轮里撞上一轮）。CUA Console 的开关关了马上再开就是这个时序。
  现在卸载要等到 `print` 查不到（最多 5 秒）才返回，`bootstrap` 遇到这一种报错每 0.1 秒重试、同样最多 5 秒，别的报错立刻报。
  改完装、再装、卸连做三轮，每一步都成，最后什么都不留。
- **再装一次就是重启**：`--install-http` 每次都先卸再装，令牌沿用。app 更新之后常驻的还是旧进程，跑一次它才换成新的；
  在 CUA Console 里关了再开也行，但那样令牌会换。
- **CUA Console 里**：「状态」页的开关跑包里的 `cua --install-http` / `--remove-http`，报告在进程内读 `HTTP.status()`；「说明」页的
  登记命令把令牌文件的路径按 shell 的规矩加引号、放在 `$(cat …)` 里。38 种路径（空格、单双引号、`$`、反引号、`;`、`*`、
  `~`、中文……）乘 4 个 shell（`sh`、`dash`、`bash`、`zsh`），假的 `claude` 收到的参数每次都对，没有一个路径被当成命令执行。
  开关真点一下没测过：agent 点不了管理界面（不变量 13），自检里对着的是一个假引擎脚本。
- **监听地址可以换**（2026-11-29）：`--bind A` 先于 `CUA_HTTP_BIND`，再是已装 agent 的 plist 里写的，最后 `127.0.0.1`；
  端口同理（`--port`、`CUA_HTTP_PORT`、plist、47318）。所以不带参数再装一次仍是「重启」，不会把搬过的监听搬回去。
  `A` 只认四段十进制（`localhost`、`::1`、`01.2.3.4`、`127.1` 都不认）。plist 里一律写明 `--port` 和 `--bind`，
  `127.0.0.1` 也写：第一版只在别的地址时才写，agent 里的 `cua --http` 就会去读 launchd 环境里的 `CUA_HTTP_BIND`，
  而 `--http-status` 和界面照旧报 `127.0.0.1`（审查指出，没等它发生）。没有 `--bind` 的旧 plist 读作 `127.0.0.1`。
- **`0.0.0.0` 只开一个通配套接字是占不住端口的**（实测，两个普通套接字）：通配的那个在听时，另一个进程设上
  `SO_REUSEADDR` 就绑得上 `127.0.0.1:同一端口`（不设是 `EADDRINUSE`；通配那边设没设都一样），此后连 `127.0.0.1` 的
  连接归它，客户端的令牌也就给了它。反过来，一个地址被精确绑住后再绑同一个是 `EADDRINUSE`，别人绑通配也抢不走它的
  连接。所以听全部地址时：`127.0.0.1` 和本机当时有的每个 IPv4 地址各占一个套接字，`0.0.0.0` 留给以后才有的地址；
  每 2 秒看一次有没有新地址，有就补占，被别人先占了往 `http.log` 记一行。启动时哪个地址已被占就不起来。`--wide`
  里看到的是 `lsof` 列出 `*:端口`、`127.0.0.1:端口`、`L:端口`，另起的套接字绑这两个都是 `EADDRINUSE`。补占新地址
  那一步没有真测过（要换网络）。
- **搬位置就换令牌**：已装的监听换了端口或地址，`--install-http` 写一个新的随机令牌（回答里 `tokenReplaced: true`，
  审计 `{"event": "http_token", "source": "random", "moved": true}`）。旧位置从此空着，谁都能去听，还登记着旧网址的
  客户端会一直把令牌送过去；令牌不换，它在新位置就还管用。原地重装（重启）不换；自定的令牌搬完要再设一次。
  界面读引擎的回答，换了才提示「令牌已换」。
- **`http-token.new`**：换令牌时先写它再 `rename`。中途被杀会留下（0600，里面是令牌），下一次换令牌先删它，
  `--remove-http` 也删。
- **`Host` 跟着连接走**：规则 5 变成 `Host` = 这条连接落在的地址加端口。指定了地址就是那个地址；`0.0.0.0` 时每条连接
  用 `getsockname` 读它到的是哪个（读不到就当 `0.0.0.0`，什么 `Host` 都对不上）。实测（`http_transport.py --wide`，
  本机有一个局域网地址 L）：听 `0.0.0.0` 时连 `127.0.0.1` 带 `Host: 127.0.0.1:端口` 是 200，同一条
  连接带 `Host: L:端口`、`localhost:端口`、`0.0.0.0:端口` 都是 403；连 L 带 `Host: L:端口` 是 200，带
  `Host: 127.0.0.1:端口` 是 403。只听 L 时连 `127.0.0.1` 是连接被拒。本机没有的地址（`192.0.2.77`）退出码 1、一句话。
  域名永远对不上，所以把自己的域名解析到这台 Mac 的网页（DNS rebinding）过不了这一条，后面还有 `Origin` 和令牌。
- **听到外面就是明文**：不是 `127.` 开头的地址，启动时往 `http.log` 记一行 `listening beyond this Mac`，`--install-http`
  也在 stderr 说一遍。没有 TLS，也不限制猜令牌的次数。系统防火墙开着时第一次听外面会弹系统的对话框（本机防火墙关着，
  没见到；测试因此在防火墙开着时跳过 `--wide`）。
- **令牌可以自己定**：16–256 个字符，字母、数字和 `- . _ ~ + /`，`=` 只能在末尾（RFC 6750 的 `b64token`）；默认生成的还是
  64 位十六进制。比较按服务端那份的长度走一遍，长度不等、前缀、多一个字符都不认。`cua --set-http-token` 从标准输入读
  （终端上用 `readpassphrase`，不回显），不收参数；`--new-http-token` 换一个随机的。写法是同目录下 0600 的新文件再
  `rename` 过去，原来是符号链接的话换掉链接本身、不动它指的文件。已加载的监听跟着重启（原 plist `bootout` 再
  `bootstrap`，不重写：重写会按调用方的环境改掉它的状态目录）；没装时只写文件，之后 `--install-http` 沿用。
  写到哪：已装 agent 的状态目录优先，不是调用方的。审计里一行 `{"event": "http_token", "source": "custom" | "random"}`。
  换过 `HOME` 的测试里可以真跑这两条命令：那里没有 plist，一次 `launchctl` 都不调。
- **CUA Console 里**（同日）：「状态」页多了地址和端口两个框、「应用」（装着的时候改了才出现）、「自定义…」「重新生成…」。
  都是包里的 `cua` 的一条命令，自定的令牌经标准输入给它，只在那张 sheet 开着时留在内存里。地址框下面一行字说谁连得上。
  真点没测过，原因同上。
- **没测的**：从 LaunchAgent 起的 `cua --http` 弹授权弹窗（测试不许弹，也不许替用户点）；登录后自动起来；默认端口 47318 上的安装；
  真装一个听在 `127.0.0.1` 以外的 agent（只测过直接起的 `cua --http --bind`）；别的机器连过来（只从本机连过本机的局域网地址）。
