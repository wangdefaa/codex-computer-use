// swift-tools-version: 5.10
import PackageDescription

// Three products from one package:
//
//   CUAEngine   the engine as a library: the service guard, the signed hop through
//               node_repl, authorisation and the tools. A rewrite in progress of the
//               Python engine in ../skill/codex-computer-use/engine, which stays the
//               one people run until this one passes the same checks.
//   cua         the engine's command line (and the stand-in for `codex app-server`
//               that the service starts).
//   CUAConsole  the window a person manages codex-computer-use in. It links
//               CUAEngine to show and edit the policy, approvals, status and
//               runtime in its own process, and still calls `cua.py` for the
//               status page's service commands and the guide; it never talks
//               to the Computer Use service itself.
let package = Package(
    name: "CUAConsole",
    platforms: [.macOS(.v14)],
    targets: [
        // bridge.js and browser-host.js go into the binary itself: one file to run, nothing beside it.
        .target(name: "CUAEngine", path: "Sources/CUAEngine",
                resources: [.embedInCode("bridge.js"), .embedInCode("browser-host.js")]),
        .executableTarget(name: "cua", dependencies: ["CUAEngine"], path: "Sources/cua"),
        .executableTarget(name: "CUAConsole", dependencies: ["CUAEngine"], path: "Sources/CUAConsole"),
    ]
)
