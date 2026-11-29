import CUAEngine
import Foundation

/// Where cua.py is and which Python runs it.
struct EngineLocation: Equatable {
    var python: String
    var script: String
    /// "bundled" for the copy inside this app; anything else is a development setup.
    var source: String

    var bundled: Bool { source == "bundled" }
    /// The skill folder the script sits in: `<skill>/bin/cua.py`.
    var skillFolder: String {
        URL(fileURLWithPath: script).deletingLastPathComponent().deletingLastPathComponent().path
    }
}

enum ConsoleEngineError: LocalizedError {
    case notFound
    case noPython
    case failed(String)
    case unreadable(String)

    var errorDescription: String? {
        switch self {
        case .notFound:
            return L("这个 app 里没有引擎，请重新下载或重新构建。", "This app carries no engine. Download or build it again.")
        case .noPython:
            return L("找不到 Python 3。在终端运行 xcode-select --install 安装命令行工具后重开这个 app。",
                     "Python 3 was not found. Run xcode-select --install in Terminal, then reopen this app.")
        case .failed(let message): return message
        case .unreadable(let message):
            return L("引擎的输出无法解析：", "The engine's output could not be read: ") + message
        }
    }
}

/// The console's interface to the engine. Policy, approval, status and runtime
/// operations run in this process through `CUAEngine`; `cua.py` is still located
/// and invoked for the status page's commands and shown in the guide.
struct Engine {
    static let skillPath = "skill/codex-computer-use"
    /// Test seam so `--selftest` can check the app when `cua.py` or Python is missing.
    static var locator: () throws -> EngineLocation = locate

    /// The copy this app carries. A binary run outside a bundle (swift build, tests)
    /// falls back to the engine the service was last given, then to a skill folder.
    static func locate() throws -> EngineLocation {
        let files = FileManager.default
        let home = files.homeDirectoryForCurrentUser.path
        let environment = ProcessInfo.processInfo.environment
        let state = environment["CUA_MCP_STATE_DIR"] ?? home + "/.codex-computer-use"
        let inUse = fromWrapper(state + "/bin/codex")

        var script: String?
        var source = ""
        if let named = environment["CUA_CONSOLE_ENGINE"], files.isReadableFile(atPath: named) {
            (script, source) = (named, "environment")
        } else if let bundled = bundledScript() {
            (script, source) = (bundled, "bundled")
        } else if let inUse {
            (script, source) = (inUse.script, "service")
        } else {
            for folder in [".claude/skills", ".codex/skills"] {
                let candidate = "\(home)/\(folder)/codex-computer-use/bin/cua.py"
                if files.isReadableFile(atPath: candidate) {
                    (script, source) = (candidate, "skill")
                    break
                }
            }
        }
        guard let script else { throw ConsoleEngineError.notFound }
        // The interpreter the service's wrapper names is the one known to work here.
        guard let python = inUse?.python ?? findPython() else { throw ConsoleEngineError.noPython }
        return EngineLocation(python: python, script: script, source: source)
    }

    static func bundledScript() -> String? {
        guard let resources = Bundle.main.resourceURL else { return nil }
        let script = resources.appendingPathComponent(skillPath + "/bin/cua.py").path
        return FileManager.default.isReadableFile(atPath: script) ? script : nil
    }

    /// A Python 3 that runs without asking for anything. `/usr/bin/python3` is a stub
    /// that offers to install the command line tools when they are missing, so it
    /// only counts once they are there.
    static func findPython() -> String? {
        let files = FileManager.default
        for path in ["/opt/homebrew/bin/python3", "/usr/local/bin/python3"]
        where files.isExecutableFile(atPath: path) {
            return path
        }
        let tools = ["/Library/Developer/CommandLineTools/usr/bin/python3",
                     "/Applications/Xcode.app/Contents/Developer/usr/bin/python3"]
        if tools.contains(where: files.isExecutableFile(atPath:)),
           files.isExecutableFile(atPath: "/usr/bin/python3") {
            return "/usr/bin/python3"
        }
        return nil
    }

    /// `<state>/bin/codex` ends in `exec <python> <cua.py> "$@"`: the engine in use.
    static func fromWrapper(_ path: String) -> EngineLocation? {
        guard let text = try? String(contentsOfFile: path, encoding: .utf8) else { return nil }
        for line in text.split(separator: "\n") where line.hasPrefix("exec ") {
            var words = shellWords(String(line.dropFirst(5)))
            if words.last == "$@" { words.removeLast() }
            guard words.count == 2 else { continue }
            let files = FileManager.default
            if files.isExecutableFile(atPath: words[0]), files.isReadableFile(atPath: words[1]),
               words[1].hasSuffix(".py") {
                return EngineLocation(python: words[0], script: words[1], source: "service")
            }
        }
        return nil
    }

    /// Words of a line a shell would see, for the quoting `shlex.quote` produces.
    static func shellWords(_ line: String) -> [String] {
        var words: [String] = []
        var word = ""
        var quote: Character?
        var started = false
        for character in line {
            if let open = quote {
                if character == open { quote = nil } else { word.append(character) }
            } else if character == "'" || character == "\"" {
                quote = character
                started = true
            } else if character == " " {
                if started || !word.isEmpty { words.append(word) }
                word = ""
                started = false
            } else {
                word.append(character)
            }
        }
        if started || !word.isEmpty { words.append(word) }
        return words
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
                process.executableURL = URL(fileURLWithPath: location.python)
                process.arguments = [location.script] + arguments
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

    /// A command whose output is text for a person (`--preflight`, `--stop-daemon`).
    func text(_ arguments: [String]) async throws -> String {
        let output = try await run(arguments)
        let said = String(decoding: output.stdout, as: UTF8.self)
        return said.isEmpty ? output.stderr : said
    }
}
