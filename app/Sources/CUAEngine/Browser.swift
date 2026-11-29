import Foundation

/// A browser call that failed, or a browser surface that is missing.
///
/// Kept apart from `EngineError` because the client treats the two differently, as
/// the Python engine does with its `BrowserError` and `ReplError`: only this kind is
/// tried again while a host flaps, and only this kind becomes a hint in
/// browser_status. The tools hand it on as `EngineError.runtime`, so nothing outside
/// the browser files ever sees it.
struct BrowserError: Error, LocalizedError {
    let message: String
    let kind: String?
    let flapping: Bool
    let claimedBySelf: Bool

    init(_ message: String, kind: String? = nil, flapping: Bool = false, claimedBySelf: Bool = false) {
        self.message = message
        self.kind = kind
        self.flapping = flapping
        self.claimedBySelf = claimedBySelf
    }

    var errorDescription: String? { message }
}

/// Texts as Python's `str` reads and writes them, for the places where the two
/// engines must take a value the same way: an id, a url, a line of `lsof`.
enum PythonText {
    /// Python 3.9's exact `str.isspace()` set (29 Unicode scalars).
    static func isSpace(_ scalar: Unicode.Scalar) -> Bool {
        switch scalar.value {
        case 0x0009...0x000D, 0x001C...0x0020, 0x0085, 0x00A0, 0x1680,
             0x2000...0x200A, 0x2028, 0x2029, 0x202F, 0x205F, 0x3000:
            return true
        default:
            return false
        }
    }

    /// `str.strip()`: trims Python's exact whitespace scalars with no Foundation string API.
    static func strip(_ text: String) -> String {
        let scalars = text.unicodeScalars
        var start = scalars.startIndex
        while start < scalars.endIndex, isSpace(scalars[start]) { start = scalars.index(after: start) }
        var end = scalars.endIndex
        while end > start {
            let previous = scalars.index(before: end)
            if !isSpace(scalars[previous]) { break }
            end = previous
        }
        return String(scalars[start..<end])
    }

    /// Exact code-point equality (unlike Swift's `==`, which applies Unicode canonical equivalence).
    static func equals(_ one: String, _ other: String) -> Bool {
        one.unicodeScalars.elementsEqual(other.unicodeScalars)
    }

    /// Exact code-point prefix check (unlike `String.hasPrefix`, which stops on grapheme boundaries).
    static func hasPrefix(_ text: String, _ prefix: String) -> Bool {
        text.unicodeScalars.starts(with: prefix.unicodeScalars)
    }

    /// Exact code-point suffix check (unlike `String.hasSuffix`, which stops on grapheme boundaries).
    static func hasSuffix(_ text: String, _ suffix: String) -> Bool {
        let haystack = Array(text.unicodeScalars), needle = Array(suffix.unicodeScalars)
        guard haystack.count >= needle.count else { return false }
        return haystack[(haystack.count - needle.count)...].elementsEqual(needle)
    }

    /// Exact code-point substring check (unlike `String.contains`, which matches grapheme clusters).
    static func contains(_ text: String, _ needle: String) -> Bool {
        let target = Array(needle.unicodeScalars)
        if target.isEmpty { return true }
        let scalars = Array(text.unicodeScalars)
        guard scalars.count >= target.count else { return false }
        let limit = scalars.count - target.count
        for at in 0...limit where scalars[at] == target[0] {
            if scalars[at..<(at + target.count)].elementsEqual(target) { return true }
        }
        return false
    }

    /// Split on one Unicode scalar (unlike `String.split`, which uses grapheme clusters).
    static func split(_ text: String, on separator: Unicode.Scalar,
                      omittingEmptySubsequences: Bool = false) -> [String] {
        var parts: [String] = []
        var current = String.UnicodeScalarView()
        for scalar in text.unicodeScalars {
            if scalar == separator {
                if !omittingEmptySubsequences || !current.isEmpty { parts.append(String(current)) }
                current = String.UnicodeScalarView()
            } else {
                current.append(scalar)
            }
        }
        if !omittingEmptySubsequences || !current.isEmpty { parts.append(String(current)) }
        return parts
    }

    /// `str.splitlines()`: every kind of line break ends a line, and a break at the
    /// very end adds no empty one.
    static func lines(_ text: String) -> [String] {
        var lines: [String] = [], current = String.UnicodeScalarView(), open = false
        let scalars = Array(text.unicodeScalars)
        var at = 0
        while at < scalars.count {
            let scalar = scalars[at]
            at += 1
            switch scalar.value {
            case 0x0A, 0x0B, 0x0C, 0x0D, 0x1C, 0x1D, 0x1E, 0x85, 0x2028, 0x2029:
                if scalar == "\r", at < scalars.count, scalars[at] == "\n" { at += 1 }
                lines.append(String(current))
                current = String.UnicodeScalarView()
                open = false
            default:
                current.append(scalar)
                open = true
            }
        }
        if open { lines.append(String(current)) }
        return lines
    }

    /// `str.lower()`: as `lowercased()`, except that a capital sigma which ends a word
    /// becomes "ς". A host is compared with the patterns of the policy file, so both
    /// engines have to lower it to the same letters.
    static func lower(_ text: String) -> String {
        let scalars = Array(text.unicodeScalars)
        var out = String.UnicodeScalarView()
        for (at, scalar) in scalars.enumerated() {
            if scalar == "\u{3A3}" {
                out.append(endsWord(scalars, at) ? "\u{3C2}" : "\u{3C3}")
            } else {
                out.append(contentsOf: scalar.properties.lowercaseMapping.unicodeScalars)
            }
        }
        return String(out)
    }

    /// True when a cased letter comes before `at` and none after it, letting pass
    /// what case ignores (an apostrophe, a full stop, an accent).
    private static func endsWord(_ scalars: [Unicode.Scalar], _ at: Int) -> Bool {
        guard let before = scalars[..<at].last(where: { !$0.properties.isCaseIgnorable }),
              before.properties.isCased else { return false }
        guard let after = scalars[(at + 1)...].first(where: { !$0.properties.isCaseIgnorable }) else { return true }
        return !after.properties.isCased
    }

    /// `str(value)` for what JSON can hold.
    static func str(_ value: Any?) -> String {
        if case .string(let text) = JSON.kind(value) { return text }
        return repr(value)
    }

    /// `repr(value)` for what JSON can hold. The keys of an object come sorted: a
    /// Swift dictionary has no order of its own to keep.
    static func repr(_ value: Any?) -> String {
        switch JSON.kind(value) {
        case .null: return "None"
        case .bool(let flag): return flag ? "True" : "False"
        case .int(let number): return String(number)
        case .double(let number):
            if number.isNaN { return "nan" }
            return number.isInfinite ? (number < 0 ? "-inf" : "inf") : String(number)
        case .string(let text): return quoted(text)
        case .array(let list): return "[" + list.map { repr($0) }.joined(separator: ", ") + "]"
        case .object(let object):
            return "{" + object.keys.sorted().map { quoted($0) + ": " + repr(object[$0]) }.joined(separator: ", ") + "}"
        case .other: return quoted(String(describing: value!))
        }
    }

    private static func quoted(_ text: String) -> String {
        let scalars = text.unicodeScalars
        let quote: Unicode.Scalar = scalars.contains("'") && !scalars.contains("\"") ? "\"" : "'"
        var out = String(quote)
        for scalar in scalars {
            switch scalar {
            case quote, "\\": out += "\\" + String(scalar)
            case "\n": out += "\\n"
            case "\r": out += "\\r"
            case "\t": out += "\\t"
            default:
                if printable(scalar) {
                    out.unicodeScalars.append(scalar)
                } else if scalar.value < 0x100 {
                    out += String(format: "\\x%02x", scalar.value)
                } else if scalar.value < 0x10000 {
                    out += String(format: "\\u%04x", scalar.value)
                } else {
                    out += String(format: "\\U%08x", scalar.value)
                }
            }
        }
        return out + String(quote)
    }

    /// `str.isprintable()` for one character.
    private static func printable(_ scalar: Unicode.Scalar) -> Bool {
        if scalar == " " { return true }
        switch scalar.properties.generalCategory {
        case .control, .format, .surrogate, .privateUse, .unassigned, .lineSeparator, .paragraphSeparator,
             .spaceSeparator:
            return false
        default: return true
        }
    }
}

/// Paths as Python's `os.path` takes them apart and resolves them. The plugin's
/// folder is reported by both engines, so both must arrive at the same spelling:
/// `realpath(3)` also corrects the case of a name, which `os.path.realpath` does not.
enum PosixPath {
    static func join(_ folder: String, _ name: String) -> String {
        if PythonText.hasPrefix(name, "/") { return name }
        return folder.isEmpty || PythonText.hasSuffix(folder, "/") ? folder + name : folder + "/" + name
    }

    /// (everything before the last component, the last component)
    static func split(_ path: String) -> (head: String, tail: String) {
        let scalars = Array(path.unicodeScalars)
        guard let slash = scalars.lastIndex(of: "/") else { return ("", path) }
        var head = Array(scalars[...slash])
        let tail = String(String.UnicodeScalarView(scalars[(slash + 1)...]))
        if !head.allSatisfy({ $0 == "/" }) {
            while head.last == "/" { head.removeLast() }
        }
        return (String(String.UnicodeScalarView(head)), tail)
    }

    static func dirname(_ path: String) -> String { split(path).head }

    static func basename(_ path: String) -> String {
        let scalars = Array(path.unicodeScalars)
        return scalars.lastIndex(of: "/").map { String(String.UnicodeScalarView(scalars[($0 + 1)...])) } ?? path
    }

    static func normalized(_ path: String) -> String {
        if path.isEmpty { return "." }
        let slashes = !PythonText.hasPrefix(path, "/") ? 0
            : (PythonText.hasPrefix(path, "//") && !PythonText.hasPrefix(path, "///") ? 2 : 1)
        var parts: [String] = []
        for part in PythonText.split(path, on: "/", omittingEmptySubsequences: true) where !PythonText.equals(part, ".") {
            if !PythonText.equals(part, "..") || (slashes == 0 && parts.isEmpty)
                || parts.last.map({ PythonText.equals($0, "..") }) == true {
                parts.append(part)
            } else if !parts.isEmpty {
                parts.removeLast()
            }
        }
        let joined = String(repeating: "/", count: slashes) + parts.joined(separator: "/")
        return joined.isEmpty ? "." : joined
    }

    private static func isLink(_ path: String) -> Bool {
        var info = stat()
        return lstat(path, &info) == 0 && (info.st_mode & S_IFMT) == S_IFLNK
    }

    private static func target(of link: String) -> String? {
        var buffer = [CChar](repeating: 0, count: Int(PATH_MAX) + 1)
        let length = readlink(link, &buffer, Int(PATH_MAX))
        return length < 0 ? nil : String(decoding: buffer[..<length].map { UInt8(bitPattern: $0) }, as: UTF8.self)
    }

    /// The path with every symbolic link in it followed, made absolute and tidy.
    static func real(_ path: String) -> String {
        var seen: [String: String?] = [:]
        let resolved = follow("", path, &seen).path
        let absolute = PythonText.hasPrefix(resolved, "/")
            ? resolved : join(FileManager.default.currentDirectoryPath, resolved)
        return normalized(absolute)
    }

    /// `path` with `rest` joined on, link by link. False when the links go in a circle.
    private static func follow(_ start: String, _ rest: String, _ seen: inout [String: String?])
        -> (path: String, ok: Bool) {
        var path = start
        var parts = PythonText.split(rest, on: "/", omittingEmptySubsequences: false)[...]
        if PythonText.hasPrefix(rest, "/") {
            path = "/"
            parts = parts.dropFirst()
        }
        while let name = parts.popFirst() {
            if name.isEmpty || PythonText.equals(name, ".") { continue }
            if PythonText.equals(name, "..") {
                if path.isEmpty {
                    path = ".."
                } else {
                    let (head, tail) = split(path)
                    path = PythonText.equals(tail, "..") ? join(join(head, ".."), "..") : head
                }
                continue
            }
            let next = join(path, name)
            guard isLink(next) else {
                path = next
                continue
            }
            let left = parts.joined(separator: "/")
            if let known = seen[next] {
                // Followed before; one still being followed is a link that leads to itself.
                guard let known else { return (join(next, left), false) }
                path = known
                continue
            }
            seen[next] = .some(nil)
            let (landed, ok) = follow(path, target(of: next) ?? "", &seen)
            guard ok else { return (join(landed, left), false) }
            path = landed
            seen[next] = landed
        }
        return (path, true)
    }

    /// True for a regular file, a link to one included.
    static func isFile(_ path: String) -> Bool {
        var info = stat()
        return stat(path, &info) == 0 && (info.st_mode & S_IFMT) == S_IFREG
    }

    static func exists(_ path: String) -> Bool {
        var info = stat()
        return lstat(path, &info) == 0
    }

    /// The names in a folder in the order the file system gives them, or nil when it
    /// cannot be listed.
    static func names(in folder: String) -> [String]? {
        guard let directory = opendir(folder) else { return nil }
        defer { closedir(directory) }
        var names: [String] = []
        while let entry = readdir(directory) {
            let room = MemoryLayout.size(ofValue: entry.pointee.d_name)
            let name = withUnsafePointer(to: &entry.pointee.d_name) {
                $0.withMemoryRebound(to: CChar.self, capacity: room) { String(cString: $0) }
            }
            if name != ".", name != ".." { names.append(name) }
        }
        return names
    }

    /// The order Python sorts texts in: by code point.
    static func precedes(_ one: String, _ other: String) -> Bool {
        one.unicodeScalars.lexicographicallyPrecedes(other.unicodeScalars)
    }
}

/// Chromium browsers, reached through OpenAI's Chrome plugin.
///
/// The Computer Use socket has no browser surface at all, and the plugin's own
/// `browser-service` does not hand its backend to a runtime started independently.
/// What does work is talking to the **extension host**: the native messaging process
/// a browser starts when the plugin's extension connects, which speaks JSON-RPC 2.0
/// in frames of a 4-byte little-endian length on a unix socket in
/// `/tmp/codex-browser-use/`.
///
///     our node_repl kernel --(unix socket, framed JSON-RPC)--> extension host
///         --(native messaging)--> the browser extension --> your tab
///
/// This part finds the plugin and the hosts that are running. Nothing here connects
/// to anything: a host serves a single connection and exits as soon as it closes, so
/// a probe would end the host that was wanted.
enum Browser {
    /// Extension hosts and the plugin's browser services meet here. A variable so
    /// that a test can look in a folder of its own: no test may list the real one.
    static var socketDirectory = "/tmp/codex-browser-use"

    /// What the desktop app keeps about the hosts it registered.
    static var registry: String {
        Config.join(Config.home, "Library/Application Support/OpenAI/Codex/chrome-native-hosts-v2.json")
    }

    /// The plugin cache, and below it where a host binary sits:
    /// <cache>/<source>/chrome/<version>/extension-host/macos/<arch>/<name>.
    static var pluginCache: String { Config.join(Config.home, ".codex/plugins/cache") }
    static let pluginPattern = ["*", "chrome", "*", "extension-host", "macos", "*", "*"]

    static let hostHint = "no Chrome extension host is running. Start Chrome (or another supported "
        + "Chromium browser) with the Codex/ChatGPT extension installed and open its "
        + "side panel, then retry."
    /// The native messaging host a browser starts, as it shows up in `lsof`.
    static let hostProcessMarkers = ["for Chrome", "extension-host", "codex-chrome-native-host"]
    /// Page text returned by browser_tab_context, in characters.
    static let textLimit = 40000

    // MARK: the plugin

    struct Plugin {
        let source: String
        let version: String
        let host: String
    }

    /// Where the Chrome plugin lives, or nil when it is not installed.
    ///
    /// Installed means its extension host is there: the binary the browser starts and
    /// the one these tools talk to. The scripts beside it are not a sign either way;
    /// they change from one plugin version to the next.
    static func pluginPaths() -> Plugin? { registryPaths() ?? cachePaths() }

    private static func usable(_ path: Any?) -> Bool {
        guard let path = path as? String, !path.isEmpty else { return false }
        return PosixPath.isFile(Config.expandUser(path))
    }

    /// The best entry of the registry the desktop app maintains (newest first).
    private static func registryPaths() -> Plugin? {
        guard let data = Files.read(registry), let held = JSON.parse(data) as? [String: Any] else { return nil }
        let entries = (held["entries"] as? [Any] ?? []).compactMap { $0 as? [String: Any] }
        func updated(_ entry: [String: Any]) -> String {
            JSON.truthy(entry["updatedAt"]) ? PythonText.str(entry["updatedAt"]) : ""
        }
        // Newest first; entries of the same moment stay in the order they are written in.
        let newest = entries.enumerated().sorted { one, other in
            let (first, second) = (updated(one.element), updated(other.element))
            if first.unicodeScalars.elementsEqual(second.unicodeScalars) { return one.offset < other.offset }
            return PosixPath.precedes(second, first)
        }
        for (_, entry) in newest {
            let host = (entry["paths"] as? [String: Any])?["extensionHostPath"]
            if usable(host), let host = host as? String { return plugin(at: host) }
        }
        return nil
    }

    private static func cachePaths() -> Plugin? {
        let found = matches(pluginCache, pluginPattern[...]).sorted { PosixPath.precedes($1, $0) }
        return found.first { usable($0) }.map(plugin(at:))
    }

    /// What `glob` finds under `folder` for components that are a name or `*`.
    static func matches(_ folder: String, _ pattern: ArraySlice<String>) -> [String] {
        guard PosixPath.exists(folder) else { return [] }
        guard let name = pattern.first else { return [folder] }
        if name != "*" { return matches(Config.join(folder, name), pattern.dropFirst()) }
        return (PosixPath.names(in: folder) ?? []).filter { !PythonText.hasPrefix($0, ".") }
            .flatMap { matches(Config.join(folder, $0), pattern.dropFirst()) }
    }

    /// The plugin an extension host binary belongs to: its folder and its version.
    static func plugin(at host: String) -> Plugin {
        let host = PosixPath.real(Config.expandUser(host))
        var root = host
        for _ in 0..<4 { root = PosixPath.dirname(root) }  // <name>, <arch>, macos, extension-host
        return Plugin(source: root, version: PosixPath.basename(root), host: host)
    }

    // MARK: the hosts that are running

    /// What `lsof -nP -U -Fpcn` prints: every unix socket and who holds it. nil when
    /// it could not be asked. A variable so that a test can answer in its place.
    static var lsof: () -> String? = {
        Shell.run(["/usr/sbin/lsof", "-nP", "-U", "-Fpcn"], timeout: 5)?.out
    }

    /// socket path → (command name, pid) for the unix sockets bound under `directory`.
    ///
    /// Tells the extension host from the plugin's browser-service sockets that live in
    /// the same folder (and belong to other runtimes, which must be left alone).
    /// `lsof -- <path>` does not match a unix socket by its path on current macOS, so
    /// all of them are listed once and ours picked by name. `ps` is of no use inside
    /// a sandbox; `lsof` is.
    static func socketHolders(_ directory: String) -> [String: (command: String?, pid: String?)] {
        guard let printed = lsof() else { return [:] }
        var prefixScalars = Array(directory.unicodeScalars)
        while prefixScalars.last == "/" { prefixScalars.removeLast() }
        prefixScalars.append("/")
        let prefix = String(String.UnicodeScalarView(prefixScalars))
        var holders: [String: (command: String?, pid: String?)] = [:]
        var command: String?, pid: String?
        for line in PythonText.lines(printed) {
            let kind = line.unicodeScalars.first, rest = String(line.unicodeScalars.dropFirst())
            if kind == "p" {
                pid = PythonText.strip(rest)
                command = nil
            } else if kind == "c" {
                command = PythonText.strip(rest)
            } else if kind == "n", rest.unicodeScalars.starts(with: prefix.unicodeScalars) {
                holders[PythonText.strip(rest)] = (command, pid)
            }
        }
        return holders
    }

    static func isHost(_ command: String?) -> Bool {
        guard let command, !command.isEmpty else { return false }
        let lowered = PythonText.lower(command)
        return hostProcessMarkers.contains { PythonText.contains(lowered, PythonText.lower($0)) }
    }

    /// (socket path, host pid) for the extension hosts running right now.
    ///
    /// Files left behind by earlier hosts have no holder, so they drop out. There is
    /// no connect probe, on purpose: a host serves a single connection and exits as
    /// soon as that connection closes, so probing would end the host that is wanted.
    static func hosts(_ directory: String) -> [(path: String, pid: String?)] {
        guard let names = PosixPath.names(in: directory) else { return [] }
        let holders = socketHolders(directory)
        return names.filter { PythonText.hasSuffix($0, ".sock") }.map { Config.join(directory, $0) }.compactMap { path in
            guard let holder = holders[path], isHost(holder.command) else { return nil }
            return (path, holder.pid)
        }
    }

    /// When a file last changed, as seconds; 0 for one that cannot be looked at.
    static func modified(_ path: String) -> Double {
        var info = stat()
        guard stat(path, &info) == 0 else { return 0 }
        return Double(info.st_mtimespec.tv_sec) + 1e-9 * Double(info.st_mtimespec.tv_nsec)
    }

    /// Sockets an extension host holds right now, newest first.
    static func hostSockets(_ directory: String? = nil) -> [String] {
        hosts(directory ?? socketDirectory).map { (path: $0.path, modified: modified($0.path)) }.enumerated()
            .sorted { one, other in
                one.element.modified == other.element.modified ? one.offset < other.offset
                    : one.element.modified > other.element.modified
            }.map(\.element.path)
    }

    /// One entry per running extension host: the browser behind it, or nil.
    ///
    /// A browser starts the host itself when its extension connects, so the host's
    /// parent process is the browser ("ego lite", "Google Chrome"). Read from the
    /// process table; nothing is connected to. nil where the parent cannot be read
    /// (inside a sandbox) or is not an app.
    static func connectedBrowsers(_ directory: String? = nil) -> [String?] {
        hosts(directory ?? socketDirectory).map { parentApp($0.pid) }
    }

    /// The process that started `pid`, or nil when that cannot be read.
    static func parent(of pid: Int32) -> Int32? {
        var info = proc_bsdinfo()
        let size = Int32(MemoryLayout<proc_bsdinfo>.size)
        guard proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, &info, size) == size else { return nil }
        return Int32(bitPattern: info.pbi_ppid)
    }

    /// Where the program a process runs is, or nil when that cannot be read.
    static func program(of pid: Int32) -> String? {
        var buffer = [CChar](repeating: 0, count: 4096)
        guard proc_pidpath(pid, &buffer, 4096) > 0 else { return nil }
        return String(cString: buffer)
    }

    /// The app a program belongs to: the first `<name>.app` on its path.
    static func app(in path: String) -> String? {
        PythonText.split(path, on: "/", omittingEmptySubsequences: false)
            .first { PythonText.hasSuffix($0, ".app") }
            .map { String($0.unicodeScalars.dropLast(4)) }
    }

    /// The name of the app bundle that started process `pid`, or nil.
    static func parentApp(_ pid: String?) -> String? {
        guard let pid = pid.flatMap({ Int32(PythonText.strip($0)) }), let parent = parent(of: pid),
              let path = program(of: parent) else { return nil }
        return app(in: path)
    }

    // MARK: what a host says

    /// True for errors that mean "the host moved", not "the request was wrong".
    static func flapping(_ message: String) -> Bool {
        let text = PythonText.lower(message)
        return ["not connected to an extension host", "timed out waiting for", "closed the connection",
                "closed before response", ": not connected", ": timed out", ": connection closed"]
            .contains { PythonText.contains(text, $0) }
    }

    /// Reduce a raw extension-host error to a fixed short class without echoing it.
    static func classifyHostError(_ error: Any?, sessionID: String? = nil)
        -> (kind: String, flapping: Bool, claimedBySelf: Bool) {
        let raw: Any? = (error as? [String: Any]).map { $0["message"] ?? NSNull() } ?? error
        let text: String
        if raw == nil || raw is NSNull {
            text = ""
        } else {
            text = PythonText.str(raw)
        }
        let lowered = PythonText.lower(text)
        if PythonText.contains(lowered, "not connected to an extension host") {
            return ("not connected", true, false)
        }
        if PythonText.contains(lowered, "timed out waiting for") {
            return ("timed out", true, false)
        }
        if PythonText.contains(lowered, "closed the connection")
            || PythonText.contains(lowered, "closed before response") {
            return ("connection closed", true, false)
        }
        if PythonText.contains(lowered, "already part of browser session") {
            let own = sessionID.map { !$0.isEmpty && PythonText.contains(text, $0) } ?? false
            return ("already claimed", false, own)
        }
        if ["no tab with id", "tab not found", "no such tab"].contains(where: { PythonText.contains(lowered, $0) }) {
            return ("tab not found", false, false)
        }
        if ["cannot access", "cannot be scripted", "chrome://"].contains(where: { PythonText.contains(lowered, $0) }) {
            return ("page cannot be scripted", false, false)
        }
        if ["debugger is not attached", "not attached"].contains(where: { PythonText.contains(lowered, $0) }) {
            return ("not attached", false, false)
        }
        if ["no such turn", "session not found", "no active session"]
            .contains(where: { PythonText.contains(lowered, $0) }) {
            return ("session not found", false, false)
        }
        if PythonText.contains(lowered, "cannot find context")
            || (PythonText.contains(lowered, "context") && PythonText.contains(lowered, "not found")) {
            return ("context unavailable", false, false)
        }
        if PythonText.contains(lowered, "network policy") {
            return ("network policy refused", false, false)
        }
        return ("extension host error", false, false)
    }

    /// Fixed sentence for a node_repl failure: never echoes kernel stdout/stderr.
    static func kernelErrorMessage(_ error: Error) -> String {
        let raw = (error as? EngineError)?.message ?? error.localizedDescription
        let text = PythonText.lower(raw)
        if PythonText.contains(text, "timed out") { return "browser kernel timed out" }
        if ["not running", "exited", "closed"].contains(where: { PythonText.contains(text, $0) }) {
            return "browser kernel is not running"
        }
        if ["not installed", "not found"].contains(where: { PythonText.contains(text, $0) }) {
            return "browser kernel is not available"
        }
        return "browser kernel call failed"
    }

    /// A tab's id as the extension wants it: an integer to its chrome.tabs API, though
    /// it arrives as a string in a tool's arguments.
    static func tabID(_ value: Any?) -> TabID {
        let text = PythonText.strip(PythonText.str(value))
        let scalars = text.unicodeScalars
        let digits = scalars.first == "-" ? scalars.dropFirst() : scalars[...]
        guard !digits.isEmpty, digits.allSatisfy({ $0.value >= 48 && $0.value <= 57 }) else { return .text(text) }
        if let number = Int(text) { return .number(number) }
        return .text(text)
    }

    /// The JSON value the kernel wrote.
    ///
    /// node_repl can put notes (e.g. "Warning: … was declared with const") on lines
    /// before the value, so it is read from the first line that starts a JSON
    /// document; whatever follows the document is not looked at.
    static func jsonReply(_ text: String?) -> Any? {
        guard let text else { return nil }
        let scalars = Array(text.unicodeScalars)
        var line = 0
        while line <= scalars.count {
            var at = line
            while at < scalars.count, scalars[at] == " " || scalars[at] == "\t" { at += 1 }
            if at < scalars.count, scalars[at] == "[" || scalars[at] == "{", let end = documentEnd(scalars, at),
               let value = parse(String(String.UnicodeScalarView(scalars[at..<end]))) {
                return value
            }
            guard let newline = scalars[line...].firstIndex(of: "\n") else { break }
            line = newline + 1
        }
        return nil
    }

    /// Where the object or array that opens at `start` closes, or nil when it does not.
    private static func documentEnd(_ scalars: [Unicode.Scalar], _ start: Int) -> Int? {
        var depth = 0, at = start, quoted = false
        while at < scalars.count {
            let scalar = scalars[at]
            if quoted {
                if scalar == "\\" { at += 2; continue }
                if scalar == "\"" { quoted = false }
            } else if scalar == "\"" {
                quoted = true
            } else if scalar == "{" || scalar == "[" {
                depth += 1
            } else if scalar == "}" || scalar == "]" {
                depth -= 1
                if depth == 0 { return at + 1 }
            }
            at += 1
        }
        return nil
    }

    /// JSON as a page or a host wrote it. JavaScript writes half of a surrogate pair
    /// as an escape (a page text cut in the middle of an emoji ends in one), which
    /// the system's parser refuses outright; such a half is read as U+FFFD.
    static func parse(_ text: String) -> Any? {
        JSON.parse(text) ?? JSON.parse(withoutLoneSurrogates(text))
    }

    static func withoutLoneSurrogates(_ text: String) -> String {
        let scalars = Array(text.unicodeScalars)
        /// The code unit of the `\uXXXX` escape at `at`, or nil when there is none.
        func unit(_ at: Int) -> UInt32? {
            guard at + 5 < scalars.count, scalars[at] == "\\", scalars[at + 1] == "u" else { return nil }
            return UInt32(String(String.UnicodeScalarView(scalars[(at + 2)...(at + 5)])), radix: 16)
        }
        var out = String.UnicodeScalarView(), at = 0
        while at < scalars.count {
            guard scalars[at] == "\\" else {
                out.append(scalars[at])
                at += 1
                continue
            }
            guard let code = unit(at) else {
                // Any other escape: the character after the backslash is not looked at again.
                out.append(contentsOf: scalars[at..<min(at + 2, scalars.count)])
                at += 2
                continue
            }
            if (0xD800...0xDBFF).contains(code), let low = unit(at + 6), (0xDC00...0xDFFF).contains(low) {
                out.append(contentsOf: scalars[at..<(at + 12)])
                at += 12
            } else if (0xD800...0xDFFF).contains(code) {
                out.append(contentsOf: "\\ufffd".unicodeScalars)
                at += 6
            } else {
                out.append(contentsOf: scalars[at..<(at + 6)])
                at += 6
            }
        }
        return String(out)
    }

    /// `json.dumps(value)`: on one line, everything outside ASCII escaped, and the
    /// keys in the order they were given. What is written into the kernel's JavaScript
    /// is written this way, so that both engines send it the same text.
    static func dumps(_ value: OrderedJSON) -> String {
        switch value {
        case .null: return "null"
        case .bool(let flag): return flag ? "true" : "false"
        case .number(let written): return written
        case .string(let text): return JSON.literal(text)
        case .array(let items): return "[" + items.map(dumps).joined(separator: ", ") + "]"
        case .object(let pairs):
            return "{" + pairs.map { JSON.literal($0.key) + ": " + dumps($0.value) }.joined(separator: ", ") + "}"
        }
    }

    // MARK: status

    /// The browser's part of computer_use_status: the plugin, and the extension hosts
    /// a browser is running right now with the browsers those belong to. Read from the
    /// process table, never connected to.
    static func report() -> [String: Any] {
        let plugin = pluginPaths()
        let browsers = plugin == nil ? [] : connectedBrowsers()
        return [
            "browserPlugin": plugin?.source ?? "(not installed)",
            "browserPluginVersion": plugin?.version ?? NSNull(),
            "browserHosts": browsers.count,
            "browserApps": Set(browsers.compactMap { $0 }.filter { !$0.isEmpty }).sorted(by: PosixPath.precedes),
        ]
    }
}

/// A tab's id: a number wherever it can be read as one, else the text it came as.
enum TabID: Hashable, Comparable {
    case number(Int)
    case text(String)

    /// The id as a JSON value.
    var json: Any {
        switch self {
        case .number(let number): return number
        case .text(let text): return text
        }
    }

    var ordered: OrderedJSON {
        switch self {
        case .number(let number): return .number(String(number))
        case .text(let text): return .string(text)
        }
    }

    /// The id as it is written into a message.
    var written: String {
        switch self {
        case .number(let number): return String(number)
        case .text(let text): return text
        }
    }

    static func < (one: TabID, other: TabID) -> Bool {
        switch (one, other) {
        case (.number(let first), .number(let second)): return first < second
        case (.text(let first), .text(let second)): return PosixPath.precedes(first, second)
        case (.number, .text): return true
        case (.text, .number): return false
        }
    }
}
