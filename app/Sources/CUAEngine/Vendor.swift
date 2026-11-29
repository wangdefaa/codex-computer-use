import Foundation

/// The runtime: OpenAI's Computer Use service and the two binaries beside it, taken
/// out of the Codex desktop build. Reached through `--fetch-vendor [VERSION]`,
/// `--install-vendor` and `--restore-vendor`; it lands in
/// ~/.codex-computer-use/vendor/macos.
///
///     1. read the Sparkle appcast and pick a build (a verified one, or the newest)
///     2. download the archive and check its Ed25519 signature (pinned public key)
///     3. extract only the three runtime pieces, not the whole app
///     4. codesign-verify every piece and confirm OpenAI's team identifier
///     5. install the tree, keeping the one it replaces, and write provenance.json
///
/// Both checks are required and neither can be switched off:
///
///   * the Ed25519 signature over the archive, against the Sparkle public key the
///     Codex app itself embeds. It authenticates any version, so "latest" is as
///     trustworthy as a verified one.
///   * `codesign --verify --strict` plus a TeamIdentifier check on every extracted
///     component.
///
/// Every line the Python engine writes to stderr while it works is handed to a
/// `Log` here, without its prefix, so that a caller in the same process gets the
/// same lines the command line shows.
public enum Vendor {
    public typealias Log = (String) -> Void

    // MARK: feed and trust constants

    static let feedURL = "https://persistent.oaistatic.com/codex-app-prod/appcast.xml"

    /// Sparkle's Ed25519 public key as the Codex app carries it in its Info.plist
    /// (SUPublicEDKey). If OpenAI rotates it, verification fails loudly; an archive
    /// is never accepted unsigned.
    static let sparklePublicKey = "mNfr1v9t63BfgDtlw4C8lRvSY6uMggIXABDOCi3tS6k="

    /// OpenAI OpCo, LLC. Every component is signed by this team.
    static let expectedTeamID = "2DC432GLL2"

    /// The outer bundle is named ChatGPT.app but is the Codex desktop app.
    static let feedAppName = "ChatGPT.app"
    static let expectedBundleID = Config.codexBundleID
    static let serviceIdentifier = Config.cuaBundleID
    static let serviceName = Config.vendorServiceSubpath
    /// Where the runtime lives inside the Codex app bundle; the same layout is read
    /// out of a downloaded archive.
    static let cuaRel = "Contents/Resources/cua_node"
    static let serviceInCuaNode = "lib/node_modules/@oai/sky/" + Config.vendorServiceSubpath
    static let serviceRel = cuaRel + "/" + serviceInCuaNode

    static let sparkleNamespace = "http://www.andymatuschak.org/xml-namespaces/sparkle"
    static let userAgent = "codex-computer-use/\(Config.version) (vendor fetcher)"

    struct Verified {
        let version: String
        let build: String
        let note: String
    }

    /// Builds this project has been exercised against; `--fetch-vendor` with no
    /// version takes the newest one still on the feed. The smoke test passing
    /// against a build is what earns a place in this table.
    static let verifiedVersions = [
        Verified(version: "26.1120.50957", build: "30866", note: "macOS 27.2, arm64; service 26.1119.1002056"),
        Verified(version: "26.924.22138", build: "11645",
                 note: "earlier baseline (macOS 27.0, arm64); no longer on the feed"),
    ]

    static let chunk = 1 << 20

    /// Why a step stopped: what the Python engine prints as `fetch-vendor: …` before
    /// it exits with status 1.
    static func die(_ message: String) -> EngineError { .fatal("fetch-vendor: " + message) }

    // MARK: a build on the feed

    struct Release {
        var version = ""
        var build = ""
        var date = ""
        var minimumSystem = ""
        var arch = ""
        var url = ""
        var length = 0
        var edSignature = ""
        /// Set on the one picked from the project's verified list.
        var verified = false

        init() {}

        /// From the shape `plain` gives, for what a test hands in.
        init(_ plain: [String: Any]) {
            version = (plain["version"] as? String) ?? ""
            build = (plain["build"] as? String) ?? ""
            date = (plain["date"] as? String) ?? ""
            minimumSystem = (plain["min_os"] as? String) ?? ""
            arch = (plain["arch"] as? String) ?? ""
            url = (plain["url"] as? String) ?? ""
            length = (plain["length"] as? Int) ?? 0
            edSignature = (plain["ed_signature"] as? String) ?? ""
            verified = JSON.truthy(plain["verified"])
        }

        /// The release as the Python engine holds it.
        var plain: [String: Any] {
            var out: [String: Any] = ["version": version, "build": build, "date": date, "min_os": minimumSystem,
                                      "arch": arch, "url": url, "length": length, "ed_signature": edSignature]
            if verified { out["verified"] = true }
            return out
        }

        /// The first sixteen characters of the date: "Fri, 20 Nov 2026".
        var day: String { String(String.UnicodeScalarView(date.unicodeScalars.prefix(16))) }
    }

    // MARK: the appcast

    /// The Sparkle feed as a list of releases, newest first. Throws when it is not XML.
    static func parseAppcast(_ payload: Data) throws -> [Release] {
        let document: XMLDocument
        do {
            document = try XMLDocument(data: payload, options: [.nodeLoadExternalEntitiesNever, .nodePreserveWhitespace])
        } catch {
            throw EngineError.runtime(error.localizedDescription)
        }
        guard let root = document.rootElement() else { throw EngineError.runtime("no element found") }
        var releases: [Release] = []
        // Every <item> below the root, in the order the document has them.
        func walk(_ element: XMLElement) {
            for case let node as XMLElement in element.children ?? [] {
                if named(node, "item"), let found = release(node) { releases.append(found) }
                walk(node)
            }
        }
        walk(root)
        // Dated releases by date, newest first; undated ones last; ties as the feed has them.
        let keyed = releases.enumerated().map { (at: $0.offset, moment: epoch($0.element.date), release: $0.element) }
        return keyed.sorted { one, other in
            switch (one.moment, other.moment) {
            case (let a?, let b?): return a != b ? a > b : one.at < other.at
            case (nil, nil): return one.at < other.at
            default: return one.moment != nil
            }
        }.map(\.release)
    }

    private static func named(_ node: XMLNode, _ name: String, _ uri: String = "") -> Bool {
        node.localName == name && (node.uri ?? "") == uri
    }

    private static func child(_ parent: XMLElement, _ name: String, _ uri: String = "") -> XMLElement? {
        for case let node as XMLElement in parent.children ?? [] where named(node, name, uri) { return node }
        return nil
    }

    /// What an element says before its first child element, without the blanks around it.
    private static func text(_ element: XMLElement?) -> String {
        var out = ""
        for node in element?.children ?? [] {
            if node.kind == .element { break }
            if node.kind == .text { out += node.stringValue ?? "" }
        }
        return out.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private static func attribute(_ element: XMLElement, _ name: String, _ uri: String = "") -> String? {
        for node in element.attributes ?? [] where named(node, name, uri) { return node.stringValue }
        return nil
    }

    private static func release(_ item: XMLElement) -> Release? {
        guard let enclosure = child(item, "enclosure"), let url = attribute(enclosure, "url"), !url.isEmpty else {
            return nil
        }
        var release = Release()
        release.version = text(child(item, "title"))
        release.build = text(child(item, "version", sparkleNamespace))
        release.date = text(child(item, "pubDate"))
        release.minimumSystem = text(child(item, "minimumSystemVersion", sparkleNamespace))
        release.arch = text(child(item, "hardwareRequirements", sparkleNamespace))
        release.url = url
        release.length = attribute(enclosure, "length").flatMap(int) ?? 0
        release.edSignature = attribute(enclosure, "edSignature", sparkleNamespace) ?? ""
        return release
    }

    /// The architecture as feed file names spell it.
    static func feedArch() -> String {
        let machine = self.machine()
        return ["arm64": "arm64", "aarch64": "arm64", "x86_64": "x64", "amd64": "x64"][machine] ?? machine
    }

    /// What `uname -m` says.
    static func machine() -> String {
        var system = utsname()
        uname(&system)
        return withUnsafeBytes(of: &system.machine) { String(decoding: $0.prefix { $0 != 0 }, as: UTF8.self) }
    }

    static func archMatches(_ release: Release, _ arch: String) -> Bool {
        let declared = release.arch.trimmingCharacters(in: .whitespacesAndNewlines)
        if !declared.isEmpty { return declared.lowercased() == arch.lowercased() }
        // No hardwareRequirements: fall back to the URL name.
        return release.url.contains("-\(arch)-")
    }

    // MARK: picking one

    /// Pick one release, or say why none matched.
    static func selectRelease(_ releases: [Release], arch: String, version: String? = nil,
                              latest: Bool = false) throws -> Release {
        let pool = releases.filter { archMatches($0, arch) }
        guard !pool.isEmpty else {
            let available = Set(releases.map { $0.arch.isEmpty ? "?" : $0.arch }).sorted(by: scalarOrder)
            throw die("the feed publishes no \(arch) build (feed architectures: \(available.joined(separator: ", "))).\n"
                + "  On a machine that already has Codex installed, copy its runtime "
                + "with --install-vendor.")
        }
        if let version, !version.isEmpty { return try pickVersion(pool, version, arch) }
        if latest { return pool[0] }
        return try pickVerified(pool)
    }

    private static func pickVersion(_ pool: [Release], _ wanted: String, _ arch: String) throws -> Release {
        if let found = pool.first(where: { wanted == $0.version || wanted == $0.build }) { return found }
        let newest = pool.prefix(10).map { "    \($0.version)  \($0.day)  build \($0.build)" }
        throw die("version \(repr(wanted)) is not in the feed. Newest \(min(pool.count, 10)) published for \(arch):\n"
            + newest.joined(separator: "\n"))
    }

    /// The versions on the verified list, the newest first.
    static func verifiedNewestFirst() -> [String] {
        func numbers(_ version: String) -> [Int] {
            version.components(separatedBy: ".").filter { !$0.isEmpty && $0.utf8.allSatisfy { $0 >= 48 && $0 <= 57 } }
                .map { Int($0) ?? 0 }
        }
        // Newest first; of two that count the same, the one listed first stays first.
        return verifiedVersions.map(\.version).enumerated().sorted { one, other in
            let a = numbers(one.element), b = numbers(other.element)
            return a != b ? b.lexicographicallyPrecedes(a) : one.offset < other.offset
        }.map(\.element)
    }

    /// The default: the newest build this project has been tested against.
    private static func pickVerified(_ pool: [Release]) throws -> Release {
        let verified = verifiedNewestFirst()
        for version in verified {
            if var found = pool.first(where: { $0.version == version }) {
                found.verified = true
                return found
            }
        }
        throw die("none of the verified versions (\(verified.joined(separator: ", "))) are still published.\n"
            + "  The feed only keeps recent builds. Re-run with --fetch-vendor latest, or pick one\n"
            + "  from --vendor-list and certify it by running the smoke test.")
    }

    // MARK: dates

    private static let dayNames = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
    private static let monthNames = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec",
                                     "january", "february", "march", "april", "may", "june", "july", "august",
                                     "september", "october", "november", "december"]
    private static let zones = ["UT": 0, "UTC": 0, "GMT": 0, "Z": 0, "AST": -400, "ADT": -300, "EST": -500,
                                "EDT": -400, "CST": -600, "CDT": -500, "MST": -700, "MDT": -600, "PST": -800,
                                "PDT": -700]

    struct Moment {
        var year: Int, month: Int, day: Int, hour: Int, minute: Int, second: Int
        /// Seconds east of UTC; nil when the date names no zone.
        var offset: Int?
    }

    /// An RFC 2822 date taken apart as leniently as Python's `email.utils` does it:
    /// the two engines must put the feed's builds in the same order.
    static func parseDate(_ text: String) -> Moment? {
        var data = text.split(whereSeparator: \.isWhitespace).map(String.init)
        guard !data.isEmpty else { return nil }
        // The day of the week, with or without a blank after its comma.
        if data[0].hasSuffix(",") || dayNames.contains(data[0].lowercased()) {
            data.removeFirst()
        } else if let comma = data[0].lastIndex(of: ",") {
            data[0] = String(data[0][data[0].index(after: comma)...])
        }
        if data.count == 3 {  // "20-Nov-26 18:22:11 GMT"
            let parts = data[0].components(separatedBy: "-")
            if parts.count == 3 { data = parts + data[1...] }
        }
        if data.count == 4 {
            let last = data[3]
            if let sign = last.firstIndex(of: "+") ?? last.firstIndex(of: "-"), sign > last.startIndex {
                data.replaceSubrange(3..., with: [String(last[..<sign]), String(last[sign...])])
            } else {
                data.append("")
            }
        }
        guard data.count >= 5 else { return nil }
        var (dd, mm, yy, tm, tz) = (data[0], data[1], data[2], data[3], data[4])
        guard !dd.isEmpty, !mm.isEmpty, !yy.isEmpty else { return nil }
        mm = mm.lowercased()
        if !monthNames.contains(mm) {
            (dd, mm) = (mm, dd.lowercased())
            guard monthNames.contains(mm) else { return nil }
        }
        var month = (monthNames.firstIndex(of: mm) ?? 0) + 1
        if month > 12 { month -= 12 }
        if dd.hasSuffix(",") { dd.removeLast() }
        if let colon = yy.firstIndex(of: ":"), colon > yy.startIndex { (yy, tm) = (tm, yy) }
        if yy.hasSuffix(",") {
            yy.removeLast()
            guard !yy.isEmpty else { return nil }
        }
        if let first = yy.utf8.first, !(48...57).contains(first) { (yy, tz) = (tz, yy) }
        if tm.hasSuffix(",") { tm.removeLast() }
        var clock = tm.components(separatedBy: ":")
        if clock.count == 1, clock[0].contains(".") { clock = clock[0].components(separatedBy: ".") }
        guard clock.count == 2 || clock.count == 3 else { return nil }
        guard var year = int(yy), let day = int(dd), let hour = int(clock[0]), let minute = int(clock[1]),
              let second = clock.count == 3 ? int(clock[2]) : 0 else { return nil }
        // Two digits: 69-99 are the last century, 0-68 this one.
        if year < 100 { year += year > 68 ? 1900 : 2000 }
        tz = tz.uppercased()
        var offset = zones[tz] ?? int(tz)
        if offset == 0, tz.hasPrefix("-") { offset = nil }
        if let hhmm = offset, hhmm != 0 {
            let size = abs(hhmm)
            offset = (hhmm < 0 ? -1 : 1) * ((size / 100) * 3600 + (size % 100) * 60)
        }
        return Moment(year: year, month: month, day: day, hour: hour, minute: minute, second: second, offset: offset)
    }

    /// Seconds since 1970 for an RFC 2822 date, or nil.
    static func epoch(_ date: String) -> Int? {
        guard let moment = parseDate(date), (1...9999).contains(moment.year), (1...12).contains(moment.month),
              (0...23).contains(moment.hour), (0...59).contains(moment.minute), (0...59).contains(moment.second)
        else { return nil }
        let leap = moment.year % 4 == 0 && (moment.year % 100 != 0 || moment.year % 400 == 0)
        let lengths = [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
        guard moment.day >= 1, moment.day <= lengths[moment.month - 1] else { return nil }
        guard let offset = moment.offset else {
            // No zone given: the time is this machine's own.
            var parts = DateComponents()
            (parts.year, parts.month, parts.day) = (moment.year, moment.month, moment.day)
            (parts.hour, parts.minute, parts.second) = (moment.hour, moment.minute, moment.second)
            var calendar = Calendar(identifier: .gregorian)
            calendar.timeZone = TimeZone.current
            return calendar.date(from: parts).map { Int($0.timeIntervalSince1970.rounded(.down)) }
        }
        guard abs(offset) < 86400 else { return nil }
        // Days since 1970-01-01 in the proleptic Gregorian calendar.
        let y = moment.month <= 2 ? moment.year - 1 : moment.year
        let era = (y >= 0 ? y : y - 399) / 400
        let yearOfEra = y - era * 400
        let dayOfYear = (153 * (moment.month + (moment.month > 2 ? -3 : 9)) + 2) / 5 + moment.day - 1
        let dayOfEra = yearOfEra * 365 + yearOfEra / 4 - yearOfEra / 100 + dayOfYear
        let days = era * 146097 + dayOfEra - 719468
        return days * 86400 + moment.hour * 3600 + moment.minute * 60 + moment.second - offset
    }
}

// MARK: what Python's standard library does with paths, numbers and text

/// The Python engine names paths with `os.path` and messages with `%r`. For both
/// engines to write the same paths and the same words, the same rules are here.
extension Vendor {
    /// Strings in the order Python sorts them: by code point.
    static func scalarOrder(_ one: String, _ other: String) -> Bool {
        Array(one.unicodeScalars).lexicographicallyPrecedes(Array(other.unicodeScalars))
    }

    /// `int(text)`: blanks around it, a sign, and single underscores between digits.
    static func int(_ text: String) -> Int? {
        var digits = text.trimmingCharacters(in: .whitespacesAndNewlines)
        var negative = false
        if digits.hasPrefix("-") || digits.hasPrefix("+") {
            negative = digits.hasPrefix("-")
            digits.removeFirst()
        }
        guard !digits.isEmpty, !digits.hasPrefix("_"), !digits.hasSuffix("_"), !digits.contains("__") else { return nil }
        let plain = digits.replacingOccurrences(of: "_", with: "")
        guard plain.utf8.allSatisfy({ $0 >= 48 && $0 <= 57 }), let value = Int(plain) else { return nil }
        return negative ? -value : value
    }

    /// `%r` of a string, or of None.
    static func repr(_ text: String?) -> String {
        guard let text else { return "None" }
        let quote: Unicode.Scalar = text.contains("'") && !text.contains("\"") ? "\"" : "'"
        var out = String(quote)
        for scalar in text.unicodeScalars {
            switch scalar {
            case "\\": out += "\\\\"
            case "\n": out += "\\n"
            case "\r": out += "\\r"
            case "\t": out += "\\t"
            case quote: out += "\\" + String(quote)
            default:
                if scalar.value < 0x20 || (0x7F...0x9F).contains(scalar.value) {
                    out += String(format: "\\x%02x", scalar.value)
                } else {
                    out.unicodeScalars.append(scalar)
                }
            }
        }
        return out + String(quote)
    }

    /// `%r` of whatever an Info.plist or `codesign` gave.
    static func repr(any value: Any?) -> String {
        if case .string(let text) = JSON.kind(value) { return repr(text) }
        return str(value)
    }

    /// `%s` of whatever an Info.plist or `codesign` gave.
    static func str(_ value: Any?) -> String {
        switch JSON.kind(value) {
        case .null: return "None"
        case .bool(let flag): return flag ? "True" : "False"
        case .string(let text): return text
        default: return JSON.dumps(value)
        }
    }

    /// `%-Ns`: the text, then blanks up to `width` characters.
    static func padded(_ text: String, _ width: Int) -> String {
        text + String(repeating: " ", count: max(width - text.unicodeScalars.count, 0))
    }

    /// `os.path.basename`: what follows the last slash.
    static func basename(_ path: String) -> String {
        path.lastIndex(of: "/").map { String(path[path.index(after: $0)...]) } ?? path
    }

    /// `os.path.split`.
    static func split(_ path: String) -> (head: String, tail: String) {
        guard let slash = path.lastIndex(of: "/") else { return ("", path) }
        var head = String(path[...slash])
        let tail = String(path[path.index(after: slash)...])
        if !head.allSatisfy({ $0 == "/" }) {
            while head.hasSuffix("/") { head.removeLast() }
        }
        return (head, tail)
    }

    /// `os.path.dirname`.
    static func dirname(_ path: String) -> String { split(path).head }

    /// `os.path.join`.
    static func join(_ first: String, _ more: String...) -> String {
        more.reduce(first) { $1.hasPrefix("/") ? $1 : Config.join($0, $1) }
    }

    /// `os.path.normpath`.
    static func normpath(_ path: String) -> String {
        guard !path.isEmpty else { return "." }
        // POSIX allows one or two slashes in front, and takes three or more as one.
        let slashes = path.hasPrefix("/") ? (path.hasPrefix("//") && !path.hasPrefix("///") ? 2 : 1) : 0
        var parts: [Substring] = []
        for part in path.split(separator: "/", omittingEmptySubsequences: true) where part != "." {
            if part != ".." || (slashes == 0 && parts.isEmpty) || parts.last == ".." {
                parts.append(part)
            } else if !parts.isEmpty {
                parts.removeLast()
            }
        }
        let joined = String(repeating: "/", count: slashes) + parts.joined(separator: "/")
        return joined.isEmpty ? "." : joined
    }

    /// `os.path.abspath`.
    static func abspath(_ path: String) -> String {
        normpath(path.hasPrefix("/") ? path : Config.join(FileManager.default.currentDirectoryPath, path))
    }

    /// `os.path.abspath(os.path.expanduser(path))`: how every destination is spelled.
    static func destination(_ path: String) -> String { abspath(Config.expandUser(path)) }

    /// `os.path.realpath`: links followed, and what does not exist kept as written.
    static func realpath(_ path: String) -> String {
        var seen: [String: String?] = [:]
        return abspath(joinReal("", path, &seen).path)
    }

    private static func joinReal(_ start: String, _ remaining: String, _ seen: inout [String: String?]) -> (path: String, ok: Bool) {
        var path = start, rest = Substring(remaining)
        if rest.hasPrefix("/") {
            rest = rest.dropFirst()
            path = "/"
        }
        while !rest.isEmpty {
            let slash = rest.firstIndex(of: "/")
            let name = String(rest[..<(slash ?? rest.endIndex)])
            rest = slash.map { rest[rest.index(after: $0)...] } ?? ""
            if name.isEmpty || name == "." { continue }
            if name == ".." {
                if path.isEmpty {
                    path = ".."
                } else {
                    let (head, tail) = split(path)
                    path = tail == ".." ? join(head, "..", "..") : head
                }
                continue
            }
            let next = join(path, name)
            var info = stat()
            guard lstat(next, &info) == 0, info.st_mode & S_IFMT == S_IFLNK else {
                path = next
                continue
            }
            if let known = seen[next] {
                if let resolved = known {
                    path = resolved
                    continue
                }
                return (join(next, String(rest)), false)  // a link that leads back to itself
            }
            seen[next] = .some(nil)
            let target = (try? FileManager.default.destinationOfSymbolicLink(atPath: next)) ?? ""
            let (resolved, ok) = joinReal(path, target, &seen)
            guard ok else { return (join(resolved, String(rest)), false) }
            path = resolved
            seen[next] = .some(resolved)
        }
        return (path, true)
    }

    /// What Python says of a system call that failed: `[Errno 2] No such file or
    /// directory: 'a' -> 'b'`.
    static func osError(_ code: Int32, _ path: String, _ other: String? = nil) -> EngineError {
        .runtime("[Errno \(code)] \(String(cString: strerror(code))): \(repr(path))" + (other.map { " -> " + repr($0) } ?? ""))
    }

    /// `os.makedirs(path, exist_ok=True)`.
    static func makedirs(_ path: String) throws {
        var (head, tail) = split(path)
        if tail.isEmpty { (head, tail) = split(head) }
        if !head.isEmpty, !tail.isEmpty, !FileManager.default.fileExists(atPath: head) {
            try makedirs(head)
            if tail == "." { return }
        }
        guard mkdir(path, 0o777) == 0 || Config.isDirectory(path) else { throw osError(errno, path) }
    }

    /// `os.path.lexists`: true for any entry at `path`, broken symlinks included.
    static func lexists(_ path: String) -> Bool {
        var info = stat()
        return lstat(path, &info) == 0
    }

    /// `os.rename`.
    static func move(_ from: String, _ to: String) throws {
        guard rename(from, to) == 0 else { throw osError(errno, from, to) }
    }

    /// `shutil.rmtree(path, ignore_errors=True)`.
    static func removeTree(_ path: String) {
        try? FileManager.default.removeItem(atPath: path)
    }

    /// `tempfile.gettempdir()`: the first of $TMPDIR, $TEMP, $TMP, /tmp, /var/tmp,
    /// /usr/tmp and the working directory that can be written to.
    static func tempDir() -> String {
        var candidates = ["TMPDIR", "TEMP", "TMP"].compactMap { Config.environment[$0].flatMap { $0.isEmpty ? nil : $0 } }
        candidates += ["/tmp", "/var/tmp", "/usr/tmp", FileManager.default.currentDirectoryPath]
        let usable = candidates.map(abspath).first { Config.isDirectory($0) && access($0, W_OK | X_OK) == 0 }
        return usable ?? abspath(candidates[0])
    }
}
