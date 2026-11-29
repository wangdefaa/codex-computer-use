import Foundation

/// The accessibility text as a caller must see it: one line per node.
///
/// Everything here goes by Unicode scalars, as the Python engine does by code
/// points, so the two cut a text at the same places whatever it holds ("\r\n" is one
/// `Character` to Swift, and a search by characters would miss the line break in it).
enum StateText {
    typealias Scalars = [Unicode.Scalar]

    static let focused = Scalars("The focused UI element is ".unicodeScalars)
    /// What can follow the nodes instead of, or after, the focused element: the
    /// selected text in a fence, the selected elements, and a note about either.
    static let selectedText = Scalars("Selected text: ```".unicodeScalars)
    static let selectedNodes = Scalars("Selected:".unicodeScalars)
    static let note = Scalars("Note: Pay special attention".unicodeScalars)
    static let newline: Unicode.Scalar = "\n"
    static let escapedNewline = Scalars("\\n".unicodeScalars)

    /// The line breaks inside element values shown as `\n`, so every node is one line.
    ///
    /// The service prints a value as it is: the second line of a text area starts at
    /// column 0 and reads like another node. A line that does not start like a node
    /// is therefore joined to the node above it. One that does (a value's own
    /// "3 apples") cannot be told from a node in general and stays where it is,
    /// except in the focused element: the text repeats that element in full after
    /// the nodes, which gives its exact extent. Indices are never touched, and what
    /// follows the nodes (the selection and the note about it) is passed through.
    static func oneLinePerNode(_ text: String) -> String {
        let all = Scalars(text.unicodeScalars)
        var tree = all, focus: Scalars?, rest: Scalars = []
        if let cut = rfind(all, [newline] + focused), startsNode(all, at: cut + 1 + focused.count) {
            var held = Scalars(all[(cut + 1 + focused.count)...])
            let stops = [find(held, [newline] + selectedText),
                         find(held, [newline] + selectedNodes + [newline]),
                         find(held, [newline] + note)].compactMap { $0 }
            if let stop = stops.min() {
                rest = Scalars(held[stop...])
                held = Scalars(held[..<stop])
            }
            focus = held
            tree = joinFocused(Scalars(all[..<cut]), held)
        }
        let lines = tree.split(separator: newline, omittingEmptySubsequences: false).map(Scalars.init)
        var shown: [Scalars] = [], inNode = false
        for (position, line) in lines.enumerated() {
            if endsNodes(line) {
                shown += lines[position...]
                break
            }
            // A blank line right before what follows the nodes separates the two;
            // anywhere else in a node it is the value's own trailing line break.
            let separator = line.isEmpty && (position + 1 == lines.count || endsNodes(lines[position + 1]))
            if startsNode(line, at: 0) {
                shown.append(line)
                inNode = true
            } else if inNode, !separator {
                shown[shown.count - 1] += escapedNewline + line
            } else {
                shown.append(line)
                inNode = false
            }
        }
        if let focus { shown.append(focused + escaped(focus) + rest) }
        var out = String.UnicodeScalarView()
        for (position, line) in shown.enumerated() {
            if position > 0 { out.append(newline) }
            out.append(contentsOf: line)
        }
        return String(out)
    }

    /// `tree` with the focused element's lines joined, wherever it stands as a node.
    static func joinFocused(_ tree: Scalars, _ focus: Scalars) -> Scalars {
        guard focus.contains(newline) else { return tree }
        var start = find(tree, focus)
        while let at = start {
            let lineStart = (tree[..<at].lastIndex(of: newline) ?? -1) + 1
            let end = at + focus.count
            if isIndent(tree[lineStart..<at]), end == tree.count || tree[end] == newline {
                return Scalars(tree[..<at]) + escaped(focus) + Scalars(tree[end...])
            }
            start = find(tree, focus, from: at + 1)
        }
        return tree
    }

    static func escaped(_ scalars: Scalars) -> Scalars {
        var out = Scalars()
        out.reserveCapacity(scalars.count)
        for scalar in scalars {
            if scalar == newline { out += escapedNewline } else { out.append(scalar) }
        }
        return out
    }

    static func endsNodes(_ line: Scalars) -> Bool {
        line == selectedNodes || line.starts(with: selectedText) || line.starts(with: note)
    }

    /// `[~+]?\t*`, the whole of it: what stands before a node on its line.
    static func isIndent(_ scalars: ArraySlice<Unicode.Scalar>) -> Bool {
        var rest = scalars
        if let first = rest.first, first == "~" || first == "+" { rest = rest.dropFirst() }
        return rest.allSatisfy { $0 == "\t" }
    }

    /// `[~+]?\t*\d+ ` at `at`: how a node's line starts, in a tree and (after ~ or +)
    /// in a diff. A line of a value can start the same way: "3 apples".
    static func startsNode(_ scalars: Scalars, at: Int) -> Bool {
        var position = at
        guard position <= scalars.count else { return false }
        if position < scalars.count, scalars[position] == "~" || scalars[position] == "+" { position += 1 }
        while position < scalars.count, scalars[position] == "\t" { position += 1 }
        let digits = position
        while position < scalars.count, scalars[position].properties.generalCategory == .decimalNumber {
            position += 1
        }
        return position > digits && position < scalars.count && scalars[position] == " "
    }

    static func find(_ hay: Scalars, _ needle: Scalars, from: Int = 0) -> Int? {
        guard !needle.isEmpty, hay.count >= needle.count, from <= hay.count - needle.count else { return nil }
        let first = needle[0]
        for start in from...(hay.count - needle.count) where hay[start] == first {
            if hay[start..<(start + needle.count)].elementsEqual(needle) { return start }
        }
        return nil
    }

    static func rfind(_ hay: Scalars, _ needle: Scalars) -> Int? {
        guard !needle.isEmpty, hay.count >= needle.count else { return nil }
        let first = needle[0]
        for start in stride(from: hay.count - needle.count, through: 0, by: -1) where hay[start] == first {
            if hay[start..<(start + needle.count)].elementsEqual(needle) { return start }
        }
        return nil
    }

    /// Validate `query` and `max_elements` for `get_app_state` (and `--debug-dump state-narrow`),
    /// before anything is sent to the service.
    static func parseNarrowing(_ arguments: [String: Any]) throws -> (query: String?, limit: Int?) {
        var query: String?
        if let raw = arguments["query"], !(raw is NSNull) {
            guard case .string(let text) = JSON.kind(raw) else {
                throw EngineError.runtime("query must be a string")
            }
            guard text.unicodeScalars.count <= 200 else {
                throw EngineError.runtime("query must be at most 200 Unicode scalars")
            }
            if !PythonText.strip(text).isEmpty { query = text }
        }
        var limit: Int?
        if let raw = arguments["max_elements"], !(raw is NSNull) {
            guard case .int(let count) = JSON.kind(raw), count >= 1 else {
                throw EngineError.runtime("max_elements must be a whole number >= 1")
            }
            limit = Int(count)
        }
        return (query, limit)
    }

    /// Only the nodes matching `query`, each with the nodes it is inside, and at most
    /// `limit` of them. What stands before the nodes and after them stays as it is,
    /// and so do the kept lines: indices and indentation are the full tree's. What was
    /// left out is said in a line after the last node shown.
    static func narrowed(_ text: String, query: String?, limit: Int?) -> String {
        let activeQuery = query.flatMap { PythonText.strip($0).isEmpty ? nil : $0 }
        guard activeQuery != nil || limit != nil else { return text }

        let lines = Scalars(text.unicodeScalars)
            .split(separator: newline, omittingEmptySubsequences: false).map(Scalars.init)

        var footerStart = lines.count
        var firstNode: Int?
        for (index, line) in lines.enumerated() {
            if endsNodes(line) || line.starts(with: focused) {
                footerStart = index
                break
            }
            if firstNode == nil, startsNode(line, at: 0) {
                firstNode = index
            }
        }

        // The blank lines between the nodes and what follows stay with what follows,
        // so the notes come right after the last node shown.
        var nodesEnd = footerStart
        while nodesEnd > 0, lines[nodesEnd - 1].isEmpty { nodesEnd -= 1 }
        let before = Array(lines[..<(firstNode ?? nodesEnd)])
        let after = Array(lines[nodesEnd...])

        struct Node {
            let depth: Int
            let body: Scalars
            var lines: [Scalars]
        }

        var nodes: [Node] = []
        if let start = firstNode {
            for line in lines[start..<nodesEnd] {
                if startsNode(line, at: 0) {
                    let (depth, bodyStart) = nodeParts(line)
                    nodes.append(Node(depth: depth, body: Scalars(line[bodyStart...]), lines: [line]))
                } else if !nodes.isEmpty {
                    nodes[nodes.count - 1].lines.append(line)
                }
            }
        }

        let total = nodes.count
        var matchCount = 0
        let keptIndices: [Int]
        if let activeQuery {
            let needle = Scalars(PythonText.lower(activeQuery).unicodeScalars)
            var parents = [Int?](repeating: nil, count: total)
            var stack: [Int] = []
            var kept = [Bool](repeating: false, count: total)
            for index in 0..<total {
                while let top = stack.last, nodes[top].depth >= nodes[index].depth {
                    stack.removeLast()
                }
                parents[index] = stack.last
                stack.append(index)

                let bodyText = String(String.UnicodeScalarView(nodes[index].body))
                let loweredBody = Scalars(PythonText.lower(bodyText).unicodeScalars)
                if find(loweredBody, needle) != nil {
                    matchCount += 1
                    var cursor: Int? = index
                    while let at = cursor, !kept[at] {
                        kept[at] = true
                        cursor = parents[at]
                    }
                }
            }
            keptIndices = (0..<total).filter { kept[$0] }
        } else {
            keptIndices = Array(0..<total)
        }

        let shownIndices: [Int]
        if let limit {
            shownIndices = Array(keptIndices.prefix(max(0, limit)))
        } else {
            shownIndices = keptIndices
        }

        var out: [Scalars] = before
        for index in shownIndices {
            out += nodes[index].lines
        }

        if let activeQuery {
            let quoted = JSON.dumps(activeQuery, ensureASCII: true)
            let summary: String
            if matchCount > 0 {
                summary = "[query \(quoted): \(matchCount) of \(total) elements match; shown with the elements they are inside]"
            } else {
                summary = "[query \(quoted): none of \(total) elements match]"
            }
            out.append(Scalars(summary.unicodeScalars))
        }
        if limit != nil, shownIndices.count < keptIndices.count {
            let cut = "[\(shownIndices.count) of \(keptIndices.count) elements shown; raise max_elements or narrow the query for the rest]"
            out.append(Scalars(cut.unicodeScalars))
        }
        out += after

        var joined = String.UnicodeScalarView()
        for (position, line) in out.enumerated() {
            if position > 0 { joined.append(newline) }
            joined.append(contentsOf: line)
        }
        return String(joined)
    }

    /// (tab depth, scalar offset of text after index and its single following space)
    /// for a line where `startsNode(line, at: 0)` holds.
    private static func nodeParts(_ line: Scalars) -> (depth: Int, bodyStart: Int) {
        var position = 0
        if position < line.count, line[position] == "~" || line[position] == "+" { position += 1 }
        let tabs = position
        while position < line.count, line[position] == "\t" { position += 1 }
        let depth = position - tabs
        while position < line.count, line[position].properties.generalCategory == .decimalNumber {
            position += 1
        }
        // `startsNode` already checked the single space after the digits.
        return (depth, position + 1)
    }
}

/// Screenshots: reading the one the service made, and keeping the copies the
/// command line writes.
enum Screenshots {
    /// (base64, media type) of a skyshot. The service hands back JPEG although the
    /// name says `.png`, so the type is read from the bytes and not assumed.
    static func read(_ url: String) throws -> (String, String) {
        if url.hasPrefix("data:") {
            let parts = url.split(separator: ",", maxSplits: 1, omittingEmptySubsequences: false)
            let header = String(parts[0].dropFirst(5))
            let mime = header.split(separator: ";", maxSplits: 1, omittingEmptySubsequences: false).first.map(String.init) ?? ""
            return (parts.count > 1 ? String(parts[1]) : "", mime.isEmpty ? "image/png" : mime)
        }
        guard url.hasPrefix("file://") else {
            throw EngineError.runtime("a screenshot the service did not leave in a file: \(url.prefix(40))")
        }
        let bare = String(url.dropFirst("file://".count))
        let path = URL(string: url)?.path ?? bare.removingPercentEncoding ?? bare
        guard let payload = Files.read(path) else { throw EngineError.runtime("cannot read \(url)") }
        return (payload.base64EncodedString(), mime(of: payload))
    }

    static func mime(of payload: Data) -> String {
        let head = [UInt8](payload.prefix(12))
        if head.starts(with: [0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A]) { return "image/png" }
        if head.starts(with: [0xFF, 0xD8, 0xFF]) { return "image/jpeg" }
        if head.count == 12, head.starts(with: Array("RIFF".utf8)), Array(head[8...]) == Array("WEBP".utf8) {
            return "image/webp"
        }
        if head.starts(with: Array("GIF8".utf8)) { return "image/gif" }
        return "image/png"
    }

    static let extensions = ["image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"]

    /// A fresh, timestamped path under <state>/<kind>/. The stamp goes down to the
    /// millisecond: a name that only carried the second let one screenshot replace
    /// another.
    static func stateFile(_ kind: String, _ name: String) throws -> String {
        let directory = Config.join(Config.stateDir(), kind)
        try FileManager.default.createDirectory(atPath: directory, withIntermediateDirectories: true)
        var now = Date()
        while true {
            let milliseconds = Int(now.timeIntervalSince1970 * 1000) % 1000
            let stamp = Files.stamp("yyyyMMdd-HHmmss", at: now) + String(format: "-%03d", milliseconds)
            let path = "\(directory)/\(stamp)-\(name)"
            if !FileManager.default.fileExists(atPath: path) { return path }
            now.addTimeInterval(0.001)
        }
    }

    /// Write an image block under the state folder and return a block that points at
    /// it. `keep` is the policy's `screenshots_keep`: every call adds a file of
    /// 100-900 KB, so without a cap the folder grows by hundreds of megabytes.
    static func spill(_ block: [String: Any], tool: String, keep: Int) -> [String: Any] {
        let mime = block["mimeType"] as? String
        do {
            guard let data = (block["data"] as? String).flatMap({ Data(base64Encoded: $0) }) else {
                throw EngineError.runtime("the image is not base64")
            }
            let path = try stateFile("screenshots", tool + (mime.flatMap { extensions[$0] } ?? ".img"))
            try data.write(to: URL(fileURLWithPath: path))
            if keep > 0 { prune((path as NSString).deletingLastPathComponent, keep: keep) }
            return ["type": "image", "path": path, "mimeType": mime ?? NSNull()]
        } catch {
            let why = (error as? EngineError)?.message ?? error.localizedDescription
            return ["type": "text", "text": "[screenshot could not be saved: \(why)]"]
        }
    }

    /// What `stateFile` names a spilled screenshot: YYYYMMDD-HHMMSS-mmm-<tool>.<extension>.
    static func isSpilled(_ name: String) -> Bool {
        let scalars = Array(name.unicodeScalars)
        func digits(_ range: Range<Int>) -> Bool {
            range.upperBound <= scalars.count
                && scalars[range].allSatisfy { $0.properties.generalCategory == .decimalNumber }
        }
        guard digits(0..<8), scalars.count > 16, scalars[8] == "-", digits(9..<15), scalars[15] == "-" else {
            return false
        }
        // `.+\.(ext)$`: at least one character between the stamp and the extension.
        return [".jpg", ".png", ".webp", ".gif", ".img"].contains { name.hasSuffix($0) && scalars.count > 16 + $0.count }
    }

    /// Delete all but the `keep` newest spilled screenshots in `directory`. The stamp
    /// leads the name, so name order is age order. Files not named this way are left
    /// alone, and one that cannot be removed is skipped.
    static func prune(_ directory: String, keep: Int) {
        guard let names = try? FileManager.default.contentsOfDirectory(atPath: directory) else { return }
        let spilled = names.filter(isSpilled).sorted { Array($0.unicodeScalars).lexicographicallyPrecedes(Array($1.unicodeScalars)) }
        for name in spilled.prefix(max(spilled.count - keep, 0)) {
            try? FileManager.default.removeItem(atPath: directory + "/" + name)
        }
    }
}
