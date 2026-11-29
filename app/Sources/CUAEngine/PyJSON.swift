import Foundation

/// What the Python engine's standard library does with a file, a JSON text or a
/// value, done the same way here: `--manage` answers the console app with the
/// Python engine's own words, and writes the same bytes into the same files.
///
/// The JSON reader is CPython's C scanner (3.9 to 3.12) step by step, so a broken
/// file is described at the same line and column, and numbers come out the way
/// `json.loads` and then `json.dump` spell them: `1.50` as `1.5`, `1e5` as `100000.0`.
enum Py {
    /// A failure the Python engine would raise as an exception, in its words.
    struct Failure: Error {
        let message: String
    }

    // MARK: JSON in

    /// `json.loads(text)`: the value, with every number spelled as Python writes it again.
    static func loads(_ text: String, allowNaN: Bool = true) throws -> OrderedJSON {
        var reader = Reader(Array(text.unicodeScalars), allowNaN: allowNaN)
        return try reader.document()
    }

    /// `json.load(open(path, encoding="utf-8"))`: what an engine reads from a file
    /// it was given, with the reason it cannot, as Python gives it.
    static func load(_ path: String) throws -> OrderedJSON {
        try loads(readText(path))
    }

    /// `open(path, encoding="utf-8").read()`: decoded strictly, line ends made `\n`.
    static func readText(_ path: String) throws -> String {
        let descriptor = open(path, O_RDONLY)
        guard descriptor >= 0 else { throw Failure(message: osError(errno, path)) }
        defer { close(descriptor) }
        var data = Data(), buffer = [UInt8](repeating: 0, count: 65_536)
        while true {
            let count = read(descriptor, &buffer, buffer.count)
            if count < 0 { throw Failure(message: osError(errno)) }
            if count == 0 { break }
            data.append(contentsOf: buffer[0..<count])
        }
        return universalNewlines(try decodeUTF8(data))
    }

    /// Text mode reads "\r\n" and a lone "\r" as "\n".
    static func universalNewlines(_ text: String) -> String {
        guard text.unicodeScalars.contains("\r") else { return text }
        var out = String.UnicodeScalarView(), scalars = Array(text.unicodeScalars), at = 0
        while at < scalars.count {
            if scalars[at] == "\r" {
                out.append("\n")
                if at + 1 < scalars.count, scalars[at + 1] == "\n" { at += 1 }
            } else {
                out.append(scalars[at])
            }
            at += 1
        }
        return String(out)
    }

    /// `bytes.decode("utf-8")`, failing with the message CPython's decoder gives.
    ///
    /// `escaping` is how Python reads stdin when no locale is set, which is how the
    /// console app starts it: each byte that is not UTF-8 becomes one character of its
    /// own (a lone surrogate there, U+FFFD here), so what follows keeps its position.
    static func decodeUTF8(_ data: Data, escaping: Bool = false) throws -> String {
        let bytes = [UInt8](data)
        var at = 0, out = String.UnicodeScalarView()
        func continuation(_ byte: UInt8) -> Bool { byte & 0xC0 == 0x80 }
        /// The length of the sequence at `at`, or (the bytes in error, the reason).
        func sequence() -> (Int, String?) {
            let first = bytes[at], left = bytes.count - at
            var length = 0
            switch first {
            case 0x00...0x7F: length = 1
            case 0xC2...0xDF: length = 2
            case 0xE0...0xEF: length = 3
            case 0xF0...0xF4: length = 4
            default: return (1, "invalid start byte")
            }
            // The second byte's range depends on the first: no overlong forms,
            // no surrogates, nothing past U+10FFFF.
            let low: UInt8 = first == 0xE0 ? 0xA0 : first == 0xF0 ? 0x90 : 0x80
            let high: UInt8 = first == 0xED ? 0x9F : first == 0xF4 ? 0x8F : 0xBF
            for offset in 1..<max(length, 1) {
                guard offset < left else { return (left, "unexpected end of data") }
                let byte = bytes[at + offset]
                let fits = offset == 1 ? (low...high).contains(byte) : continuation(byte)
                if !fits { return (offset, "invalid continuation byte") }
            }
            return (length, nil)
        }
        if !escaping {
            while at < bytes.count {
                let (length, reason) = sequence()
                if let reason {
                    let message = length == 1
                        ? String(format: "'utf-8' codec can't decode byte 0x%02x in position %d: ", bytes[at], at)
                        : "'utf-8' codec can't decode bytes in position \(at)-\(at + length - 1): "
                    throw Failure(message: message + reason)
                }
                at += length
            }
            return String(decoding: bytes, as: UTF8.self)
        }
        while at < bytes.count {
            let (length, reason) = sequence()
            if reason != nil {
                for _ in 0..<length { out.append("\u{FFFD}") }
            } else if length == 1 {
                out.append(Unicode.Scalar(bytes[at]))
            } else {
                out += String(decoding: bytes[at..<(at + length)], as: UTF8.self).unicodeScalars
            }
            at += length
        }
        return String(out)
    }

    /// The scanner, on code points as Python indexes a string.
    private struct Reader {
        let text: [Unicode.Scalar]
        let allowNaN: Bool
        var depth = 0

        init(_ text: [Unicode.Scalar], allowNaN: Bool = true) {
            self.text = text
            self.allowNaN = allowNaN
        }

        /// Where a value was expected and none begins (Python's StopIteration).
        struct Stop: Error { let at: Int }

        func failure(_ message: String, _ at: Int) -> Failure {
            let before = text[0..<min(at, text.count)]
            let line = before.filter { $0 == "\n" }.count + 1
            let column = at - ((before.lastIndex(of: "\n")).map { $0 } ?? -1)
            return Failure(message: "\(message): line \(line) column \(column) (char \(at))")
        }

        func space(_ from: Int) -> Int {
            var at = from
            while at < text.count, [" ", "\t", "\n", "\r"].contains(text[at]) { at += 1 }
            return at
        }

        mutating func document() throws -> OrderedJSON {
            if text.first == "\u{FEFF}" { throw failure("Unexpected UTF-8 BOM (decode using utf-8-sig)", 0) }
            let start = space(0)
            do {
                let (value, end) = try value(start)
                let rest = space(end)
                if rest != text.count { throw failure("Extra data", rest) }
                return value
            } catch let stop as Stop {
                throw failure("Expecting value", stop.at)
            }
        }

        func matches(_ word: String, at: Int) -> Bool {
            let wanted = Array(word.unicodeScalars)
            return at + wanted.count <= text.count && Array(text[at..<(at + wanted.count)]) == wanted
        }

        mutating func value(_ at: Int) throws -> (OrderedJSON, Int) {
            guard at < text.count else { throw Stop(at: at) }
            switch text[at] {
            case "\"":
                let (string, end) = try string(at + 1)
                return (.string(string), end)
            case "{", "[":
                // CPython gives up past its recursion limit; so does this, short of the stack's.
                depth += 1
                defer { depth -= 1 }
                if depth > 900 {
                    throw Failure(message: "maximum recursion depth exceeded while decoding a JSON "
                        + (text[at] == "{" ? "object" : "array") + " from a unicode string")
                }
                return text[at] == "{" ? try object(at + 1) : try array(at + 1)
            case "n" where matches("null", at: at): return (.null, at + 4)
            case "t" where matches("true", at: at): return (.bool(true), at + 4)
            case "f" where matches("false", at: at): return (.bool(false), at + 5)
            case "N" where allowNaN && matches("NaN", at: at): return (.number("NaN"), at + 3)
            case "I" where allowNaN && matches("Infinity", at: at): return (.number("Infinity"), at + 8)
            case "-" where allowNaN && matches("-Infinity", at: at): return (.number("-Infinity"), at + 9)
            default: return try number(at)
            }
        }

        func digit(_ at: Int) -> Bool { at < text.count && ("0"..."9").contains(text[at]) }

        func number(_ start: Int) throws -> (OrderedJSON, Int) {
            let last = text.count - 1
            var at = start, float = false
            if text[at] == "-" {
                at += 1
                if at > last { throw Stop(at: start) }
            }
            if ("1"..."9").contains(text[at]) {
                at += 1
                while digit(at) { at += 1 }
            } else if text[at] == "0" {
                at += 1
            } else {
                throw Stop(at: start)
            }
            if at < last, text[at] == ".", digit(at + 1) {
                float = true
                at += 2
                while digit(at) { at += 1 }
            }
            if at < last, text[at] == "e" || text[at] == "E" {
                let mark = at
                at += 1
                if at < last, text[at] == "-" || text[at] == "+" { at += 1 }
                while digit(at) { at += 1 }
                if digit(at - 1) { float = true } else { at = mark }
            }
            let written = String(String.UnicodeScalarView(text[start..<at]))
            if !float { return (.number(written == "-0" ? "0" : written), at) }
            return (.number(Py.floatRepr(Double(written) ?? .nan)), at)
        }

        func hex(_ at: Int) -> UInt32? {
            guard at < text.count, let value = UInt32(String(text[at]), radix: 16) else { return nil }
            return value
        }

        /// `scanstring`: from just past the opening quote to just past the closing one.
        func string(_ from: Int) throws -> (String, Int) {
            let begin = from - 1
            var out = String.UnicodeScalarView(), end = from
            while true {
                var next = end, found: Unicode.Scalar?
                while next < text.count {
                    let scalar = text[next]
                    if scalar == "\"" || scalar == "\\" { found = scalar; break }
                    if scalar.value <= 0x1F { throw failure("Invalid control character at", next) }
                    out.append(scalar)
                    next += 1
                }
                guard let found else { throw failure("Unterminated string starting at", begin) }
                next += 1
                if found == "\"" { return (String(out), next) }
                if next == text.count { throw failure("Unterminated string starting at", begin) }
                let kind = text[next]
                if kind != "u" {
                    end = next + 1
                    let simple: [Unicode.Scalar: Unicode.Scalar] = [
                        "\"": "\"", "\\": "\\", "/": "/", "b": "\u{08}", "f": "\u{0C}", "n": "\n", "r": "\r", "t": "\t",
                    ]
                    guard let decoded = simple[kind] else { throw failure("Invalid \\escape", end - 2) }
                    out.append(decoded)
                    continue
                }
                next += 1
                end = next + 4
                if end >= text.count { throw failure("Invalid \\uXXXX escape", next - 1) }
                var code: UInt32 = 0
                for at in next..<end {
                    guard let digit = hex(at) else { throw failure("Invalid \\uXXXX escape", end - 5) }
                    code = code << 4 | digit
                }
                if (0xD800...0xDBFF).contains(code), end + 6 < text.count, text[end] == "\\", text[end + 1] == "u" {
                    var low: UInt32 = 0
                    for at in (end + 2)..<(end + 6) {
                        guard let digit = hex(at) else { throw failure("Invalid \\uXXXX escape", end + 1) }
                        low = low << 4 | digit
                    }
                    if (0xDC00...0xDFFF).contains(low) {
                        code = 0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00)
                        end += 6
                    }
                }
                // Python keeps a lone surrogate; a Swift string cannot hold one.
                out.append(Unicode.Scalar(code) ?? "\u{FFFD}")
            }
        }

        mutating func object(_ from: Int) throws -> (OrderedJSON, Int) {
            var pairs: [(key: String, value: OrderedJSON)] = []
            var at = space(from)
            if at >= text.count || text[at] != "}" {
                while true {
                    guard at < text.count, text[at] == "\"" else {
                        throw failure("Expecting property name enclosed in double quotes", at)
                    }
                    let (key, afterKey) = try string(at + 1)
                    at = space(afterKey)
                    guard at < text.count, text[at] == ":" else { throw failure("Expecting ':' delimiter", at) }
                    let (held, afterValue) = try value(space(at + 1))
                    // A key written twice keeps its first place and takes the later value.
                    if let seen = pairs.firstIndex(where: { $0.key == key }) {
                        pairs[seen].value = held
                    } else {
                        pairs.append((key, held))
                    }
                    at = space(afterValue)
                    if at < text.count, text[at] == "}" { break }
                    guard at < text.count, text[at] == "," else { throw failure("Expecting ',' delimiter", at) }
                    at = space(at + 1)
                }
            }
            return (.object(pairs), at + 1)
        }

        mutating func array(_ from: Int) throws -> (OrderedJSON, Int) {
            var items: [OrderedJSON] = []
            var at = space(from)
            if at >= text.count || text[at] != "]" {
                while true {
                    let (item, after) = try value(at)
                    items.append(item)
                    at = space(after)
                    if at < text.count, text[at] == "]" { break }
                    guard at < text.count, text[at] == "," else { throw failure("Expecting ',' delimiter", at) }
                    at = space(at + 1)
                }
            }
            return (.array(items), at + 1)
        }
    }

    // MARK: JSON out

    /// `json.dumps(value, indent=2, sort_keys=…, ensure_ascii=…)`.
    static func dumps(_ value: OrderedJSON, sortKeys: Bool = false, ensureASCII: Bool = false) -> String {
        var out = ""
        emit(value, into: &out, depth: 0, sortKeys: sortKeys, ensureASCII: ensureASCII)
        return out
    }

    private static func emit(_ value: OrderedJSON, into out: inout String, depth: Int, sortKeys: Bool,
                              ensureASCII: Bool) {
        func pad(_ level: Int) -> String { "\n" + String(repeating: " ", count: 2 * level) }
        switch value {
        case .null: out += "null"
        case .bool(let flag): out += flag ? "true" : "false"
        case .number(let written): out += written
        case .string(let text): out += JSON.quoted(text, ensureASCII: ensureASCII)
        case .array(let items):
            if items.isEmpty { out += "[]"; return }
            out += "["
            for (position, item) in items.enumerated() {
                out += (position == 0 ? "" : ",") + pad(depth + 1)
                emit(item, into: &out, depth: depth + 1, sortKeys: sortKeys, ensureASCII: ensureASCII)
            }
            out += pad(depth) + "]"
        case .object(let pairs):
            if pairs.isEmpty { out += "{}"; return }
            out += "{"
            let ordered = sortKeys ? pairs.sorted { before($0.key, $1.key) } : pairs
            for (position, pair) in ordered.enumerated() {
                out += (position == 0 ? "" : ",") + pad(depth + 1)
                out += JSON.quoted(pair.key, ensureASCII: ensureASCII) + ": "
                emit(pair.value, into: &out, depth: depth + 1, sortKeys: sortKeys, ensureASCII: ensureASCII)
            }
            out += pad(depth) + "}"
        }
    }

    /// Python orders strings by code point; Swift's own `<` does not quite.
    static func before(_ one: String, _ other: String) -> Bool {
        one.unicodeScalars.lexicographicallyPrecedes(other.unicodeScalars) { $0.value < $1.value }
    }

    /// `repr(float)`: the shortest digits that read back as the same number, in
    /// fixed notation from 1e-4 up to 1e16 and in exponent notation beyond.
    static func floatRepr(_ value: Double) -> String {
        if value.isNaN { return "NaN" }
        if value.isInfinite { return value < 0 ? "-Infinity" : "Infinity" }
        // Swift finds the same shortest digits; only the layout is Python's own.
        var shown = "\(value.magnitude)"
        var exponent = 0
        if let mark = shown.firstIndex(where: { $0 == "e" || $0 == "E" }) {
            exponent = Int(shown[shown.index(after: mark)...]) ?? 0
            shown = String(shown[..<mark])
        }
        let parts = shown.split(separator: ".", omittingEmptySubsequences: false)
        var digits = Array(parts[0] + (parts.count > 1 ? parts[1] : ""))
        var point = parts[0].count + exponent
        while digits.first == "0" { digits.removeFirst(); point -= 1 }
        while digits.last == "0" { digits.removeLast() }
        let sign = value.sign == .minus ? "-" : ""
        if digits.isEmpty { return sign + "0.0" }
        let text = String(digits)
        if point <= -4 || point > 16 {
            let power = point - 1
            let mantissa = digits.count > 1 ? "\(digits[0])." + String(digits.dropFirst()) : String(digits[0])
            return sign + mantissa + "e" + (power < 0 ? "-" : "+") + (abs(power) < 10 ? "0" : "") + String(abs(power))
        }
        if point <= 0 { return sign + "0." + String(repeating: "0", count: -point) + text }
        if point >= digits.count { return sign + text + String(repeating: "0", count: point - digits.count) + ".0" }
        return sign + String(digits[0..<point]) + "." + String(digits[point...])
    }

    // MARK: values as Python shows them

    /// `repr(value)` for what `json.loads` gives.
    static func repr(_ value: OrderedJSON) -> String {
        switch value {
        case .null: return "None"
        case .bool(let flag): return flag ? "True" : "False"
        case .number(let written):
            switch written {
            case "NaN": return "nan"
            case "Infinity": return "inf"
            case "-Infinity": return "-inf"
            default: return written
            }
        case .string(let text): return repr(text)
        case .array(let items): return "[" + items.map(repr).joined(separator: ", ") + "]"
        case .object(let pairs): return "{" + pairs.map { repr($0.key) + ": " + repr($0.value) }.joined(separator: ", ") + "}"
        }
    }

    /// `str(value)`: a string as it is, anything else as its repr.
    static func str(_ value: OrderedJSON) -> String {
        if case .string(let text) = value { return text }
        return repr(value)
    }

    /// `repr(text)`: in single quotes unless only double ones avoid escaping,
    /// what cannot be printed escaped.
    static func repr(_ text: String) -> String {
        let quote: Unicode.Scalar = text.unicodeScalars.contains("'") && !text.unicodeScalars.contains("\"") ? "\"" : "'"
        var out = String(quote)
        for scalar in text.unicodeScalars {
            switch scalar {
            case quote, "\\": out += "\\" + String(scalar)
            case "\t": out += "\\t"
            case "\n": out += "\\n"
            case "\r": out += "\\r"
            default:
                if scalar.value < 0x20 || scalar.value == 0x7F {
                    out += String(format: "\\x%02x", scalar.value)
                } else if scalar.value < 0x7F || printable(scalar) {
                    out.unicodeScalars.append(scalar)
                } else if scalar.value <= 0xFF {
                    out += String(format: "\\x%02x", scalar.value)
                } else if scalar.value <= 0xFFFF {
                    out += String(format: "\\u%04x", scalar.value)
                } else {
                    out += String(format: "\\U%08x", scalar.value)
                }
            }
        }
        return out + String(quote)
    }

    /// `str.isprintable()` for one character: not a control, format, surrogate,
    /// private, unassigned or separator character, the plain space excepted.
    static func printable(_ scalar: Unicode.Scalar) -> Bool {
        if scalar == " " { return true }
        switch scalar.properties.generalCategory {
        case .control, .format, .surrogate, .privateUse, .unassigned, .lineSeparator, .paragraphSeparator,
             .spaceSeparator:
            return false
        default:
            return true
        }
    }

    /// The name Python gives a JSON value's type, for messages that name it.
    static func typeName(_ value: OrderedJSON) -> String {
        switch value {
        case .null: return "NoneType"
        case .bool: return "bool"
        case .number(let written): return written.contains(where: { ".eEIN".contains($0) }) ? "float" : "int"
        case .string: return "str"
        case .array: return "list"
        case .object: return "dict"
        }
    }

    /// Whether Python would call the value true.
    static func truthy(_ value: OrderedJSON) -> Bool {
        switch value {
        case .null: return false
        case .bool(let flag): return flag
        case .number(let written): return (Double(written) ?? 1) != 0
        case .string(let text): return !text.isEmpty
        case .array(let items): return !items.isEmpty
        case .object(let pairs): return !pairs.isEmpty
        }
    }

    /// `str.isspace()` for one character.
    static func space(_ scalar: Unicode.Scalar) -> Bool {
        PythonText.isSpace(scalar)
    }

    /// `float(value)` for what an approval holds as its end: nil where Python raises
    /// TypeError or ValueError.
    static func float(_ value: Any?) -> Double? {
        switch JSON.kind(value) {
        case .bool(let flag): return flag ? 1 : 0
        case .int(let number): return Double(number)
        case .double(let number): return number
        case .string(let text): return float(text)
        default: return nil
        }
    }

    /// `float(text)`: surrounding blanks, `_` between digits, any script's digits,
    /// and inf / infinity / nan in any case.
    static func float(_ text: String) -> Double? {
        var plain: [Unicode.Scalar] = []
        for scalar in text.unicodeScalars {
            if space(scalar) {
                plain.append(" ")
            } else if scalar.properties.numericType == .decimal, let digit = scalar.properties.numericValue {
                plain.append(Unicode.Scalar(0x30 + UInt32(digit))!)
            } else {
                plain.append(scalar)
            }
        }
        var start = 0
        while start < plain.count, plain[start] == " " { start += 1 }
        var end = plain.count
        while end > start, plain[end - 1] == " " { end -= 1 }
        var body = plain[start..<end]
        var sign = ""
        if let first = body.first, first == "+" || first == "-" {
            sign = String(first)
            body = body.dropFirst()
        }
        let bodyText = String(String.UnicodeScalarView(body))
        let lower = PythonText.lower(bodyText)
        if ["inf", "infinity", "nan"].contains(where: { PythonText.equals(lower, $0) }) {
            return Double(sign + lower)
        }
        // digits, optionally one `_` between two of them
        func isDigit(_ scalar: Unicode.Scalar) -> Bool { scalar.value >= 0x30 && scalar.value <= 0x39 }
        func digits(_ part: ArraySlice<Unicode.Scalar>) -> Bool {
            guard let first = part.first, let last = part.last, isDigit(first), isDigit(last) else { return false }
            var prevUnderscore = false
            for scalar in part {
                if scalar == "_" {
                    if prevUnderscore { return false }
                    prevUnderscore = true
                } else if isDigit(scalar) {
                    prevUnderscore = false
                } else {
                    return false
                }
            }
            return true
        }
        var mantissa = body, exponent: ArraySlice<Unicode.Scalar>?
        if let mark = body.firstIndex(where: { $0 == "e" || $0 == "E" }) {
            mantissa = body[..<mark]
            let rawPower = body[body.index(after: mark)...]
            var power = rawPower
            if let first = power.first, first == "+" || first == "-" { power = power.dropFirst() }
            guard digits(power) else { return nil }
            exponent = rawPower
        }
        let whole: ArraySlice<Unicode.Scalar>, fraction: ArraySlice<Unicode.Scalar>?
        if let dot = mantissa.firstIndex(of: ".") {
            whole = mantissa[..<dot]
            fraction = mantissa[mantissa.index(after: dot)...]
        } else {
            whole = mantissa
            fraction = nil
        }
        guard (whole.isEmpty || digits(whole)), fraction.map({ $0.isEmpty || digits($0) }) ?? true,
              !whole.isEmpty || !(fraction?.isEmpty ?? true) else { return nil }
        let mantissaClean = String(String.UnicodeScalarView(mantissa.filter { $0 != "_" }))
        let exponentClean = exponent.map { "e" + String(String.UnicodeScalarView($0.filter { $0 != "_" })) } ?? ""
        return Double(sign + mantissaClean + exponentClean)
    }

    // MARK: files, as Python's os module fails on them

    /// `str(OSError(code, os.strerror(code), path[, None, other]))`.
    static func osError(_ code: Int32, _ path: String? = nil, _ other: String? = nil) -> String {
        let head = "[Errno \(code)] \(String(cString: strerror(code)))"
        guard let path else { return head }
        return head + ": " + repr(path) + (other.map { " -> " + repr($0) } ?? "")
    }

    /// `os.path.split(path)`.
    static func split(_ path: String) -> (String, String) {
        PosixPath.split(path)
    }

    /// `os.makedirs(path, exist_ok=True)`: nil, or why it failed.
    static func makedirs(_ path: String) -> String? {
        var (head, tail) = split(path)
        if tail.isEmpty { (head, tail) = split(head) }
        if !head.isEmpty, !tail.isEmpty, !FileManager.default.fileExists(atPath: head) {
            if let failure = makedirs(head), !PythonText.hasPrefix(failure, "[Errno \(EEXIST)]") { return failure }
            if PythonText.equals(tail, ".") { return nil }
        }
        if mkdir(path, 0o777) != 0 {
            let code = errno
            if !Config.isDirectory(path) { return osError(code, path) }
        }
        return nil
    }

    /// The text into `<path>.tmp`, then that file in the place of `path`, as the Python
    /// engine writes its state files: nil, or why it failed (the old file then stays).
    static func replace(_ path: String, with text: String) -> String? {
        let temporary = path + ".tmp"
        let descriptor = open(temporary, O_WRONLY | O_CREAT | O_TRUNC, 0o666)
        guard descriptor >= 0 else { return osError(errno, temporary) }
        let bytes = Array(text.utf8)
        var written = 0
        while written < bytes.count {
            let count = bytes[written...].withUnsafeBytes { write(descriptor, $0.baseAddress, $0.count) }
            if count < 0 {
                let code = errno
                close(descriptor)
                return osError(code)
            }
            written += count
        }
        if close(descriptor) != 0 { return osError(errno) }
        guard rename(temporary, path) == 0 else { return osError(errno, temporary, path) }
        return nil
    }
}
