import CUAEngine
import Foundation

/// Where the `cua` binary is and where it came from.
struct EngineLocation: Equatable {
    var binary: String
    /// "bundled" for `Contents/MacOS/cua` inside this app; "environment" for
    /// `CUA_CONSOLE_ENGINE`; "development" for the sibling binary of a `swift build`.
    var source: String
    /// The skill folder inside this app's bundle when there is one, otherwise nil.
    var skillFolder: String?

    var bundled: Bool { source == "bundled" }
}

enum ConsoleEngineError: LocalizedError {
    case notFound
    case failed(String)
    case unreadable(String)

    var errorDescription: String? {
        switch self {
        case .notFound:
            return L("这个 app 里没有引擎，请重新下载或重新构建。", "This app carries no engine. Download or build it again.")
        case .failed(let message): return message
        case .unreadable(let message):
            return L("引擎的输出无法解析：", "The engine's output could not be read: ") + message
        }
    }
}

/// The console's interface to the engine. Policy, approval, status and runtime
/// operations run in this process through `CUAEngine`; the `cua` binary is located
/// and invoked for the status page's commands and shown in the guide.
struct Engine {
    static let skillPath = "skill/codex-computer-use"
    /// Test seam so `--selftest` can check the app when the `cua` binary is missing.
    static var locator: () throws -> EngineLocation = locate
    /// Snapshot seam for `HTTP.status()`; production and `--selftest` call the real one.
    static var httpStatusReader: @Sendable () -> HTTPStatus = { HTTPStatus(HTTP.status()) }

    static func isExecutableFile(_ path: String) -> Bool {
        var directory: ObjCBool = false
        return FileManager.default.fileExists(atPath: path, isDirectory: &directory)
            && !directory.boolValue
            && FileManager.default.isExecutableFile(atPath: path)
    }

    static func bundledSkillFolder() -> String? {
        guard Bundle.main.bundleURL.pathExtension == "app",
              let resources = Bundle.main.resourceURL else { return nil }
        let folder = resources.resolvingSymlinksInPath().appendingPathComponent(skillPath).path
        var directory: ObjCBool = false
        guard FileManager.default.fileExists(atPath: folder, isDirectory: &directory),
              directory.boolValue else { return nil }
        return folder
    }

    /// `CUA_CONSOLE_ENGINE` when it names an executable file; otherwise the `cua`
    /// binary sitting beside this executable (`Contents/MacOS/cua` in the app bundle,
    /// or the build's own `cua` in a `swift build` output folder).
    static func locate() throws -> EngineLocation {
        let skill = bundledSkillFolder()
        let environment = ProcessInfo.processInfo.environment
        if let named = environment["CUA_CONSOLE_ENGINE"], !named.isEmpty, isExecutableFile(named) {
            return EngineLocation(binary: named, source: "environment", skillFolder: skill)
        }
        if let executable = Bundle.main.executableURL?.resolvingSymlinksInPath() {
            let folder = executable.deletingLastPathComponent()
            let sibling = folder.appendingPathComponent("cua").path
            if isExecutableFile(sibling) {
                let bundle = Bundle.main.bundleURL.resolvingSymlinksInPath()
                let isBundled = bundle.pathExtension == "app"
                    && sibling == bundle.appendingPathComponent("Contents/MacOS/cua").path
                return EngineLocation(binary: sibling, source: isBundled ? "bundled" : "development",
                                      skillFolder: skill)
            }
        }
        throw ConsoleEngineError.notFound
    }

    /// `text` as one word of a shell command line.
    static func quoted(_ text: String) -> String {
        let plain = CharacterSet(charactersIn:
            "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789@%+=:,./-_~")
        if !text.isEmpty, text.unicodeScalars.allSatisfy(plain.contains) { return text }
        return "'" + text.replacingOccurrences(of: "'", with: "'\"'\"'") + "'"
    }

    struct Output {
        var status: Int32
        var stdout: Data
        var stderr: String
    }

    let location: EngineLocation

    /// Run the engine with `arguments`, feeding `input` to its stdin. `progress` gets
    /// each line the engine writes to stderr as it comes, on an arbitrary thread.
    func run(_ arguments: [String], input: Data? = nil,
             progress: (@Sendable (String) -> Void)? = nil) async throws -> Output {
        let location = self.location
        return try await withCheckedThrowingContinuation { continuation in
            DispatchQueue.global(qos: .userInitiated).async {
                let process = Process()
                process.executableURL = URL(fileURLWithPath: location.binary)
                process.arguments = arguments
                // The engine gets what it needs to find the user's files and nothing
                // else, so it uses the default state directory. A console started from a
                // shell that names another one (a test) manages that one instead.
                let inherited = ProcessInfo.processInfo.environment
                var environment = ["PATH": "/usr/bin:/bin:/usr/sbin:/sbin"]
                for key in ["HOME", "USER", "LOGNAME", "TMPDIR", "LANG",
                            "CUA_MCP_STATE_DIR", "CUA_MCP_POLICY"] {
                    environment[key] = inherited[key]
                }
                process.environment = environment
                let stdout = Pipe(), stderr = Pipe(), stdin = Pipe()
                process.standardOutput = stdout
                process.standardError = stderr
                process.standardInput = stdin
                do {
                    try process.run()
                } catch {
                    continuation.resume(throwing: ConsoleEngineError.failed(error.localizedDescription))
                    return
                }
                if let input { stdin.fileHandleForWriting.write(input) }
                try? stdin.fileHandleForWriting.close()
                var errors = Data()
                let reader = DispatchGroup()
                reader.enter()
                DispatchQueue.global().async {
                    var pending = Data()
                    while true {
                        let chunk = stderr.fileHandleForReading.availableData
                        if chunk.isEmpty { break }
                        errors.append(chunk)
                        guard let progress else { continue }
                        pending.append(chunk)
                        while let end = pending.firstIndex(of: 0x0A) {
                            let line = String(decoding: pending[pending.startIndex..<end], as: UTF8.self)
                            pending.removeSubrange(pending.startIndex...end)
                            progress(line)
                        }
                    }
                    if let progress, !pending.isEmpty {
                        progress(String(decoding: pending, as: UTF8.self))
                    }
                    reader.leave()
                }
                let printed = stdout.fileHandleForReading.readDataToEndOfFile()
                reader.wait()
                process.waitUntilExit()
                continuation.resume(returning: Output(
                    status: process.terminationStatus, stdout: printed,
                    stderr: String(decoding: errors, as: UTF8.self)))
            }
        }
    }

    /// `--manage operation`, run in this process through `CUAEngine` and taken
    /// through the same JSON text `cua --manage` prints so the pages receive the
    /// exact Foundation types `JSONSerialization` produced before.
    static func manage(_ operation: String, sending input: [String: Any]? = nil) async throws -> [String: Any] {
        let data = try input.map { try JSONSerialization.data(withJSONObject: $0) }
        let (status, text) = await withCheckedContinuation { (continuation: CheckedContinuation<(Int32, String), Never>) in
            DispatchQueue.global(qos: .userInitiated).async {
                let (code, answer) = Manage.run(operation, input: data)
                continuation.resume(returning: (code, Manage.json(answer, status: code)))
            }
        }
        guard let object = try? JSONSerialization.jsonObject(with: Data(text.utf8)) as? [String: Any] else {
            throw ConsoleEngineError.unreadable(String(text.prefix(300)))
        }
        if status != 0 {
            let message = object["error"] as? String ?? L("引擎拒绝了这次操作", "The engine refused")
            throw ConsoleEngineError.failed(message.replacingOccurrences(of: "codex-computer-use: ", with: ""))
        }
        return object
    }

    /// Read-only HTTP LaunchAgent and token file status, queried off the main thread.
    static func httpStatus() async -> HTTPStatus {
        let reader = httpStatusReader
        return await withCheckedContinuation { continuation in
            DispatchQueue.global(qos: .userInitiated).async {
                continuation.resume(returning: reader())
            }
        }
    }

    /// A command whose output is text for a person (`--preflight`, `--stop-daemon`).
    func text(_ arguments: [String]) async throws -> String {
        let output = try await run(arguments)
        let said = String(decoding: output.stdout, as: UTF8.self)
        return said.isEmpty ? output.stderr : said
    }
}
