# Vendored macOS runtime

`vendor/macos/` 里是本项目需要的两个 OpenAI 组件，从一台装了 Codex 的机器上**提取**而来，
目的是让一次检出即可自包含。

```
vendor/macos/
├── Codex Computer Use.app/    71 MB   SkyComputerUseService（真正的引擎）
│   └── Contents/MacOS/SkyComputerUseService
└── bin/
    ├── node_repl              18 MB   服务 socket 唯一接受的受信对端
    └── node                  122 MB   node_repl 用来跑 JS 内核的运行时
```

合计约 205 MB。

**提取步骤、查找顺序、自动安装命令见 [README.md](../README.md)。** 本文件只讲来源、校验与许可。

## 来源

| 文件 | 原始位置 |
|---|---|
| `Codex Computer Use.app` | `~/.codex/computer-use/Codex Computer Use.app` |
| `bin/node_repl` | `/Applications/ChatGPT.app/Contents/Resources/cua_node/bin/node_repl` |
| `bin/node` | `/Applications/ChatGPT.app/Contents/Resources/cua_node/bin/node` |

（`/Applications/ChatGPT.app` 即 Codex 桌面应用，bundle id 实为 `com.openai.codex`。）

## 为什么不能裁剪

`Codex Computer Use.app` 是**密封**签名包：删除或改动内部任何文件都会让
`_CodeSignature/CodeResources` 失效，进而破坏 Designated Requirement。所以整个 bundle 必须
原样拷贝（用 `ditto`）。`bin/` 下两个是带内嵌签名的独立可执行文件，单独 `cp` 不受影响。

## 校验期望值

```bash
codesign --verify --deep --strict --verbose=2 "vendor/macos/Codex Computer Use.app"
codesign -dv --verbose=2 "vendor/macos/Codex Computer Use.app/Contents/MacOS/SkyComputerUseService"
codesign -dv --verbose=2 vendor/macos/bin/node_repl
```

```
Identifier     = com.openai.sky.CUAService   (服务)
                 node_repl                   (bin/node_repl)
TeamIdentifier = 2DC432GLL2                  (OpenAI OpCo, LLC)
entitlement    = com.apple.security.application-groups
                 └─ 2DC432GLL2.com.openai.sky.CUAService
```

## 拷贝品与原件等价

- `node_repl` 仍满足服务的 `SkyIPCRequirement` —— app-group entitlement 随签名一起走。
- 服务仍保留 TCC 授权（辅助功能、屏幕录制）—— macOS 按 **bundle id + 代码要求**记录，与路径无关。
  已实测：从副本发起完整的 `get_app_state`（无障碍树 + 截图）正常。

## 许可 —— 发布前务必阅读

这些是 **OpenAI 专有软件**（Codex 插件清单里声明 `"license": "Proprietary"`）。
在你自己机器上留一份副本没问题，这正是本目录的用途。但**再分发** —— 推到公开远端、放进 release、
随产品分发 —— 是另一回事，**不在本项目能授予的任何许可范围内**。

因此 `vendor/macos/` 被列在 `.gitignore` 中：提取照常可用，但不会被误提交或误发布。
如果你确认有权分发，删掉那行即可 —— 仓库会因此增长约 205 MB。

移除本目录不影响源码的可读性：没有它时，工具会回退到本机已安装的 Codex（见 README 的查找顺序）。
