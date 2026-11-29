import Foundation

/// JSON as loose values (`[String: Any]`, `[Any]`, `String`, `NSNumber`, `NSNull`),
/// which is how the service's replies and the policy file are easiest to walk, and
/// a writer that spells them the way the Python engine's `json.dumps` does, so a
/// line either engine appends to the audit log reads the same.
enum JSON {
    static func parse(_ data: Data) -> Any? {
        guard let text = String(data: data, encoding: .utf8) else { return nil }
        return parse(text)
    }

    static func parse(_ text: String) -> Any? {
        (try? Py.loads(text))?.plain
    }

    static func object(_ text: String) -> [String: Any]? { parse(text) as? [String: Any] }

    enum Kind { case null, bool(Bool), int(Int64), double(Double), string(String), array([Any]), object([String: Any]), other }

    static func kind(_ value: Any?) -> Kind {
        guard let value, !(value is NSNull) else { return .null }
        if let text = value as? String { return .string(text) }
        if let number = value as? NSNumber {
            if CFGetTypeID(number) == CFBooleanGetTypeID() { return .bool(number.boolValue) }
            let type = String(cString: number.objCType)
            return ["d", "f"].contains(type) ? .double(number.doubleValue) : .int(number.int64Value)
        }
        if let list = value as? [Any] { return .array(list) }
        if let object = value as? [String: Any] { return .object(object) }
        return .other
    }

    /// Whether Python would call the value true: what `bool(x)` and `x or default` go by.
    static func truthy(_ value: Any?) -> Bool {
        switch kind(value) {
        case .null: return false
        case .bool(let flag): return flag
        case .int(let number): return number != 0
        case .double(let number): return number != 0
        case .string(let text): return !text.isEmpty
        case .array(let list): return !list.isEmpty
        case .object(let object): return !object.isEmpty
        case .other: return true
        }
    }

    /// `json.dumps(value, ensure_ascii=…, sort_keys=True, indent=…)`. Keys are always
    /// sorted: a Swift dictionary has no order of its own to keep.
    static func dumps(_ value: Any?, indent: Int? = nil, ensureASCII: Bool = false) -> String {
        var out = ""
        write(value, into: &out, indent: indent, depth: 0, ensureASCII: ensureASCII)
        return out
    }

    /// A string as a JSON (and so a JavaScript) literal, non-ASCII escaped.
    static func literal(_ text: String) -> String { dumps(text, ensureASCII: true) }

    private static func write(_ value: Any?, into out: inout String, indent: Int?, depth: Int, ensureASCII: Bool) {
        func pad(_ level: Int) -> String { indent.map { "\n" + String(repeating: " ", count: $0 * level) } ?? "" }
        switch kind(value) {
        case .null: out += "null"
        case .bool(let flag): out += flag ? "true" : "false"
        case .int(let number): out += String(number)
        case .double(let number): out += number.isFinite ? String(number) : "null"
        case .string(let text): out += quoted(text, ensureASCII: ensureASCII)
        case .array(let list):
            if list.isEmpty { out += "[]"; return }
            out += "["
            for (position, item) in list.enumerated() {
                out += position == 0 ? pad(depth + 1) : (indent == nil ? ", " : "," + pad(depth + 1))
                write(item, into: &out, indent: indent, depth: depth + 1, ensureASCII: ensureASCII)
            }
            out += pad(depth) + "]"
        case .object(let object):
            if object.isEmpty { out += "{}"; return }
            out += "{"
            for (position, key) in object.keys.sorted().enumerated() {
                out += position == 0 ? pad(depth + 1) : (indent == nil ? ", " : "," + pad(depth + 1))
                out += quoted(key, ensureASCII: ensureASCII) + ": "
                write(object[key], into: &out, indent: indent, depth: depth + 1, ensureASCII: ensureASCII)
            }
            out += pad(depth) + "}"
        case .other: out += quoted(String(describing: value!), ensureASCII: ensureASCII)
        }
    }

    static func quoted(_ text: String, ensureASCII: Bool) -> String {
        var out = "\""
        for scalar in text.unicodeScalars {
            switch scalar {
            case "\"": out += "\\\""
            case "\\": out += "\\\\"
            case "\n": out += "\\n"
            case "\r": out += "\\r"
            case "\t": out += "\\t"
            case "\u{08}": out += "\\b"
            case "\u{0C}": out += "\\f"
            default:
                if scalar.value < 0x20 || (ensureASCII && scalar.value > 0x7E) {
                    for unit in String(scalar).utf16 { out += String(format: "\\u%04x", unit) }
                } else {
                    out.unicodeScalars.append(scalar)
                }
            }
        }
        return out + "\""
    }
}

/// JSON that remembers the order of its keys and how its numbers were written: the
/// policy file is the user's own document, and adding one entry to it must leave the
/// rest as they wrote it. Written the way Python's `json.dump(indent=2,
/// ensure_ascii=False)` writes, so both engines leave the same file behind.
indirect enum OrderedJSON {
    case null
    case bool(Bool)
    case number(String)
    case string(String)
    case array([OrderedJSON])
    case object([(key: String, value: OrderedJSON)])

    static func parse(_ text: String) -> OrderedJSON? {
        var reader = Reader(Array(text.unicodeScalars))
        guard let value = reader.value() else { return nil }
        reader.skipSpace()
        return reader.done ? value : nil
    }

    /// The same value as `JSONSerialization` would have given it.
    var plain: Any {
        switch self {
        case .null: return NSNull()
        case .bool(let flag): return NSNumber(value: flag)
        case .number(let written):
            if let whole = Int64(written) { return NSNumber(value: whole) }
            return NSNumber(value: Double(written) ?? 0)
        case .string(let text): return text
        case .array(let items): return items.map(\.plain)
        case .object(let pairs):
            var out: [String: Any] = [:]
            for pair in pairs { out[pair.key] = pair.value.plain }
            return out
        }
    }

    subscript(key: String) -> OrderedJSON? {
        get {
            guard case .object(let pairs) = self else { return nil }
            return pairs.last { $0.key == key }?.value
        }
        set {
            guard case .object(var pairs) = self else { return }
            pairs.removeAll { $0.key == key }
            if let newValue { pairs.append((key, newValue)) }
            self = .object(pairs)
        }
    }

    /// Set `key`, in place when it is there already.
    mutating func set(_ key: String, _ value: OrderedJSON) {
        guard case .object(var pairs) = self else { return }
        if let at = pairs.firstIndex(where: { $0.key == key }) {
            pairs[at].value = value
        } else {
            pairs.append((key, value))
        }
        self = .object(pairs)
    }

    func dumps(indent: Int = 2) -> String {
        var out = ""
        write(into: &out, indent: indent, depth: 0)
        return out
    }

    private func write(into out: inout String, indent: Int, depth: Int) {
        func pad(_ level: Int) -> String { "\n" + String(repeating: " ", count: indent * level) }
        switch self {
        case .null: out += "null"
        case .bool(let flag): out += flag ? "true" : "false"
        case .number(let written): out += written
        case .string(let text): out += JSON.quoted(text, ensureASCII: false)
        case .array(let items):
            if items.isEmpty { out += "[]"; return }
            out += "["
            for (position, item) in items.enumerated() {
                out += (position == 0 ? "" : ",") + pad(depth + 1)
                item.write(into: &out, indent: indent, depth: depth + 1)
            }
            out += pad(depth) + "]"
        case .object(let pairs):
            if pairs.isEmpty { out += "{}"; return }
            out += "{"
            for (position, pair) in pairs.enumerated() {
                out += (position == 0 ? "" : ",") + pad(depth + 1)
                out += JSON.quoted(pair.key, ensureASCII: false) + ": "
                pair.value.write(into: &out, indent: indent, depth: depth + 1)
            }
            out += pad(depth) + "}"
        }
    }

    private struct Reader {
        let scalars: [Unicode.Scalar]
        var at = 0

        init(_ scalars: [Unicode.Scalar]) { self.scalars = scalars }

        var done: Bool { at >= scalars.count }
        var next: Unicode.Scalar? { at < scalars.count ? scalars[at] : nil }

        mutating func skipSpace() {
            while let scalar = next, scalar == " " || scalar == "\n" || scalar == "\t" || scalar == "\r" { at += 1 }
        }

        mutating func take(_ word: String) -> Bool {
            let wanted = Array(word.unicodeScalars)
            guard at + wanted.count <= scalars.count, Array(scalars[at..<(at + wanted.count)]) == wanted else {
                return false
            }
            at += wanted.count
            return true
        }

        mutating func value() -> OrderedJSON? {
            skipSpace()
            guard let scalar = next else { return nil }
            switch scalar {
            case "{": return object()
            case "[": return array()
            case "\"": return string().map { .string($0) }
            case "t": return take("true") ? .bool(true) : nil
            case "f": return take("false") ? .bool(false) : nil
            case "n": return take("null") ? .null : nil
            default: return number()
            }
        }

        mutating func object() -> OrderedJSON? {
            at += 1
            var pairs: [(key: String, value: OrderedJSON)] = []
            skipSpace()
            if next == "}" { at += 1; return .object(pairs) }
            while true {
                skipSpace()
                guard next == "\"", let key = string() else { return nil }
                skipSpace()
                guard next == ":" else { return nil }
                at += 1
                guard let held = value() else { return nil }
                // A key written twice keeps its place and takes the later value, as in Python.
                if let seen = pairs.firstIndex(where: { $0.key == key }) {
                    pairs[seen].value = held
                } else {
                    pairs.append((key, held))
                }
                skipSpace()
                if next == "," { at += 1; continue }
                guard next == "}" else { return nil }
                at += 1
                return .object(pairs)
            }
        }

        mutating func array() -> OrderedJSON? {
            at += 1
            var items: [OrderedJSON] = []
            skipSpace()
            if next == "]" { at += 1; return .array(items) }
            while true {
                guard let item = value() else { return nil }
                items.append(item)
                skipSpace()
                if next == "," { at += 1; continue }
                guard next == "]" else { return nil }
                at += 1
                return .array(items)
            }
        }

        mutating func number() -> OrderedJSON? {
            let start = at
            while let scalar = next, "+-0123456789.eE".unicodeScalars.contains(scalar) { at += 1 }
            let written = String(String.UnicodeScalarView(scalars[start..<at]))
            return !written.isEmpty && Double(written) != nil ? .number(written) : nil
        }

        mutating func string() -> String? {
            // The text between the quotes is handed to the system's parser, escapes and all.
            let start = at
            at += 1
            while let scalar = next {
                if scalar == "\\" { at += 2; continue }
                at += 1
                if scalar == "\"" {
                    let literal = String(String.UnicodeScalarView(scalars[start..<at]))
                    return JSON.parse(literal) as? String
                }
            }
            return nil
        }
    }
}

/// The subset of TOML that Codex's `config.toml` uses, for the one place it is read:
/// the stand-in's answer to `config/read`.
enum Toml {
    static func read(_ path: String) -> [String: Any] {
        guard let text = Files.text(path) else { return [:] }
        let root = Table()
        var section: String?
        for raw in text.components(separatedBy: .newlines) {
            let line = stripComment(raw)
            if line.hasPrefix("[") {
                let name = line.trimmingCharacters(in: CharacterSet(charactersIn: "[]")).trimmingCharacters(in: .whitespaces)
                section = name
                if line.hasPrefix("[[") {
                    if root.values[name] == nil { root.values[name] = [Any]() }
                } else {
                    _ = table(root, section)
                }
            } else if let equals = line.firstIndex(of: "=") {
                let key = line[..<equals].trimmingCharacters(in: .whitespaces)
                    .trimmingCharacters(in: CharacterSet(charactersIn: "\""))
                table(root, section).values[key] = scalar(String(line[line.index(after: equals)...])) ?? NSNull()
            }
        }
        return root.plain
    }

    /// A table that can be reached and filled while it sits inside another.
    private final class Table {
        var values: [String: Any] = [:]
        var plain: [String: Any] { values.mapValues { ($0 as? Table)?.plain ?? $0 } }
    }

    /// The table a key under `section` belongs to (made on demand). Keys inside an
    /// array of tables land in a throwaway: none is needed, and none may crash it.
    private static func table(_ root: Table, _ section: String?) -> Table {
        var node = root
        for part in section.map({ $0.split(separator: ".", omittingEmptySubsequences: false) }) ?? [] {
            let name = part.trimmingCharacters(in: .whitespaces).trimmingCharacters(in: CharacterSet(charactersIn: "\""))
            if let next = node.values[name] as? Table {
                node = next
            } else if node.values[name] == nil {
                let made = Table()
                node.values[name] = made
                node = made
            } else {
                return Table()
            }
        }
        return node
    }

    static func stripComment(_ line: String) -> String {
        var out = "", quote: Character?, escaped = false
        for character in line {
            if escaped { out.append(character); escaped = false; continue }
            if character == "\\", quote != nil { out.append(character); escaped = true; continue }
            if let open = quote {
                out.append(character)
                if character == open { quote = nil }
                continue
            }
            if character == "\"" || character == "'" { quote = character; out.append(character); continue }
            if character == "#" { break }
            out.append(character)
        }
        return out.trimmingCharacters(in: .whitespaces)
    }

    static func scalar(_ text: String) -> Any? {
        let raw = text.trimmingCharacters(in: .whitespaces)
        guard let first = raw.first else { return nil }
        if first == "\"" || first == "'" {
            guard let end = raw.lastIndex(of: first), end > raw.startIndex else { return String(raw.dropFirst()) }
            let inner = String(raw[raw.index(after: raw.startIndex)..<end])
            guard first == "\"", inner.contains("\\") else { return inner }
            return (JSON.parse("\"" + inner + "\"") as? String) ?? inner
        }
        if raw == "true" || raw == "false" { return raw == "true" }
        if let number = Int(raw) { return number }
        if let number = Double(raw) { return number }
        if raw.hasPrefix("["), raw.hasSuffix("]") {
            let inner = raw.dropFirst().dropLast().trimmingCharacters(in: .whitespaces)
            return inner.isEmpty ? [Any]() : splitList(inner).map { scalar($0) ?? NSNull() }
        }
        return raw
    }

    private static func splitList(_ inner: String) -> [String] {
        var parts: [String] = [], depth = 0, current = "", quote: Character?
        for character in inner {
            if let open = quote {
                current.append(character)
                if character == open { quote = nil }
                continue
            }
            if character == "\"" || character == "'" { quote = character; current.append(character); continue }
            if character == "[" || character == "{" { depth += 1 } else if character == "]" || character == "}" { depth -= 1 }
            if character == ",", depth == 0 { parts.append(current); current = ""; continue }
            current.append(character)
        }
        if !current.isEmpty { parts.append(current) }
        return parts
    }
}
