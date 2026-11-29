import Foundation

/// The browser: access per site, to read or to write.
///
/// The service knows nothing about browsers, so the local policy is the only gate.
/// Its `browser` section lists hosts: "read" lets the tools read page text, "write"
/// also lets them claim a tab, click and navigate, "deny" always wins. A pattern
/// covers the host and its subdomains (`github.com` covers `gist.github.com`); `*`
/// covers every site. `"browser"` in the top-level `deny` switches the tools off.
extension Authorization {
    static let browserTarget = "browser"
    /// What each level lets the tools do, as the question and the refusals put it.
    static let browserVerbs = ["read": "read pages on", "write": "click and navigate on"]

    // MARK: the host of a url

    private static let forbiddenHostScalars = Set("%#/:<>?@[\\]^|".unicodeScalars)

    /// Host of the http(s) page Chromium would load; "" when uncertain or not http(s).
    static func urlHost(_ url: Any?) -> String {
        let text = PythonText.strip(JSON.truthy(url) ? PythonText.str(url) : "")
        let scalars = Array(text.unicodeScalars)
        if scalars.isEmpty || scalars.contains(where: { $0.value <= 0x20 || $0.value == 0x7F }) { return "" }
        let afterScheme: Int
        if hasPrefixASCII(scalars, "http://") {
            afterScheme = 7
        } else if hasPrefixASCII(scalars, "https://") {
            afterScheme = 8
        } else {
            return ""
        }
        let rest = scalars[afterScheme...]
        let cut = rest.firstIndex(where: { $0 == "/" || $0 == "\\" || $0 == "?" || $0 == "#" }) ?? rest.endIndex
        var authority = rest[..<cut]
        if let at = authority.lastIndex(of: "@") {
            authority = authority[authority.index(after: at)...]
        }
        if authority.first == "[" {
            guard let close = authority.firstIndex(of: "]") else { return "" }
            let tail = authority[authority.index(after: close)...]
            if !tail.isEmpty {
                guard tail.first == ":", validPort(tail.dropFirst()) else { return "" }
            }
            let inside = String(String.UnicodeScalarView(authority[authority.index(after: authority.startIndex)..<close]))
            return canonicalIPv6(inside)
        }
        let hostSlice: ArraySlice<Unicode.Scalar>
        if let colon = authority.firstIndex(of: ":") {
            let port = authority[authority.index(after: colon)...]
            if port.contains(":") || !validPort(port) { return "" }
            hostSlice = authority[..<colon]
        } else {
            hostSlice = authority
        }
        return plainHost(String(String.UnicodeScalarView(hostSlice)))
    }

    private static func hasPrefixASCII(_ scalars: [Unicode.Scalar], _ prefix: String) -> Bool {
        let wanted = Array(prefix.unicodeScalars)
        guard scalars.count >= wanted.count else { return false }
        for index in 0..<wanted.count {
            let code = scalars[index].value
            let lowered = (code >= 0x41 && code <= 0x5A) ? (code + 0x20) : code
            if lowered != wanted[index].value { return false }
        }
        return true
    }

    private static func validPort(_ port: ArraySlice<Unicode.Scalar>) -> Bool {
        if port.isEmpty { return true }
        guard port.count <= 5, port.allSatisfy({ $0.value >= 0x30 && $0.value <= 0x39 }) else { return false }
        var value = 0
        for scalar in port { value = value * 10 + Int(scalar.value - 0x30) }
        return value <= 65535
    }

    /// `text` when it is an IPv6 address in the exact spelling Chromium serialises; "" otherwise.
    static func canonicalIPv6(_ text: String) -> String {
        let scalars = Array(text.unicodeScalars)
        guard !scalars.isEmpty, scalars.allSatisfy({ isLowerHex($0) || $0 == ":" }) else { return "" }
        let groups: [UInt16]
        if let doubleColon = (0..<(scalars.count - 1)).first(where: { scalars[$0] == ":" && scalars[$0 + 1] == ":" }) {
            let head = String(String.UnicodeScalarView(scalars[..<doubleColon]))
            let tailScalars = Array(scalars[(doubleColon + 2)...])
            if (0..<max(0, tailScalars.count - 1)).contains(where: { tailScalars[$0] == ":" && tailScalars[$0 + 1] == ":" }) {
                return ""
            }
            let tail = String(String.UnicodeScalarView(tailScalars))
            let left = head.isEmpty ? [] : head.split(separator: ":", omittingEmptySubsequences: false)
            let right = tail.isEmpty ? [] : tail.split(separator: ":", omittingEmptySubsequences: false)
            let missing = 8 - left.count - right.count
            guard missing >= 2,
                  let leftNums = ipv6Groups(left),
                  let rightNums = ipv6Groups(right) else { return "" }
            groups = leftNums + Array(repeating: 0, count: missing) + rightNums
        } else {
            let parts = text.split(separator: ":", omittingEmptySubsequences: false)
            guard parts.count == 8, let nums = ipv6Groups(parts) else { return "" }
            groups = nums
        }
        var bestStart = -1, bestLen = 0
        var runStart = 0, runLen = 0
        for (index, value) in groups.enumerated() {
            if value == 0 {
                if runLen == 0 { runStart = index }
                runLen += 1
                if runLen >= 2, runLen > bestLen {
                    bestStart = runStart
                    bestLen = runLen
                }
            } else {
                runLen = 0
            }
        }
        let canonical: String
        if bestStart < 0 {
            canonical = groups.map { String($0, radix: 16) }.joined(separator: ":")
        } else {
            let before = groups[..<bestStart].map { String($0, radix: 16) }.joined(separator: ":")
            let after = groups[(bestStart + bestLen)...].map { String($0, radix: 16) }.joined(separator: ":")
            canonical = before + "::" + after
        }
        return canonical == text ? canonical : ""
    }

    private static func isLowerHex(_ scalar: Unicode.Scalar) -> Bool {
        (scalar.value >= 0x30 && scalar.value <= 0x39) || (scalar.value >= 0x61 && scalar.value <= 0x66)
    }

    private static func ipv6Groups(_ parts: [Substring]) -> [UInt16]? {
        var out: [UInt16] = []
        out.reserveCapacity(parts.count)
        for part in parts {
            guard !part.isEmpty, part.count <= 4, let value = UInt16(part, radix: 16) else { return nil }
            out.append(value)
        }
        return out
    }

    /// ASCII domain lowered with trailing dots stripped, or canonical 4-octet IPv4.
    static func plainHost(_ raw: String) -> String {
        let scalars = Array(raw.unicodeScalars)
        guard !scalars.isEmpty,
              scalars.allSatisfy({ $0.value > 0x20 && $0.value < 0x7F && !forbiddenHostScalars.contains($0) })
        else { return "" }
        var lowered = scalars.map { scalar -> Unicode.Scalar in
            (scalar.value >= 0x41 && scalar.value <= 0x5A) ? Unicode.Scalar(scalar.value + 0x20)! : scalar
        }
        while lowered.last == "." { lowered.removeLast() }
        guard !lowered.isEmpty else { return "" }
        let host = String(String.UnicodeScalarView(lowered))
        let labels = host.split(separator: ".", omittingEmptySubsequences: false)
        let lastScalars = Array(labels[labels.count - 1].unicodeScalars)
        let isDigits = lastScalars.allSatisfy { $0.value >= 0x30 && $0.value <= 0x39 }
        let isHex = lastScalars.count >= 2 && lastScalars[0] == "0" && lastScalars[1] == "x"
            && lastScalars.dropFirst(2).allSatisfy(isLowerHex)
        if isDigits || isHex {
            guard labels.count == 4, labels.allSatisfy(ipv4Octet) else { return "" }
        }
        return host
    }

    private static func ipv4Octet(_ part: Substring) -> Bool {
        let scalars = Array(part.unicodeScalars)
        guard !scalars.isEmpty, scalars.count <= 3,
              scalars.allSatisfy({ $0.value >= 0x30 && $0.value <= 0x39 }) else { return false }
        if scalars.count > 1, scalars[0] == "0" { return false }
        var value = 0
        for scalar in scalars { value = value * 10 + Int(scalar.value - 0x30) }
        return value <= 255
    }

    // MARK: what a site may do

    /// False when the top-level deny list switches the browser tools off.
    static func browserEnabled(_ policy: Policy) -> Bool {
        !policy.deny.contains { PythonText.equals(PythonText.lower($0), browserTarget) }
    }

    /// Refuses when the top-level deny list switches the browser tools off.
    static func requireBrowser(_ policy: Policy) throws {
        if !browserEnabled(policy) {
            throw EngineError.denied("The browser is on the local deny list (\(Config.policyPath())).")
        }
    }

    static func approvalKey(_ level: String, _ host: String) -> String { "browser:\(level):\(host)" }

    /// true (allowed), false (denied) or nil (undecided: ask, or refuse). Asks nobody.
    /// `approvals` is what approvals.json holds, when the caller has read it already.
    static func browserAllowed(_ policy: Policy, _ level: String, _ host: String,
                               approvals: [String: [String: Any]]? = nil) -> Bool? {
        if policy.browserDeny.contains(where: { PythonText.equals($0, "*") })
            || hostMatches(policy.browserDeny, host) { return false }
        if host.unicodeScalars.contains("*") { return nil }
        let granted = policy.browserWrite + (level == "read" ? policy.browserRead : [])
        let stored = approvals ?? Approvals.load()
        // An approval to write is an approval to read.
        let remembered = (level == "write" ? ["write"] : ["write", "read"]).contains { name in
            let key = approvalKey(name, host)
            return Approvals.inForce(policy.sessionApprovals[key]) || Approvals.active(stored[key])
        }
        if hostMatches(granted, host) || (!host.isEmpty && remembered) || policy.mode == "open" { return true }
        return nil
    }

    /// Check one `level` ("read" or "write") operation on the page at `url`, and return
    /// its host. In "ask" mode this is where the user is asked about the site.
    static func authorizeBrowser(_ policy: inout Policy, _ level: String, _ url: Any?) throws -> String {
        // Nothing runs while an approval dialog is open, so nothing can click it.
        if ApprovalLock.pending() {
            throw EngineError.denied("An approval dialog is waiting for the user; nothing runs until it is "
                + "answered. Wait for the user instead of retrying.")
        }
        try requireBrowser(policy)
        let host = urlHost(url)
        let verdict = browserAllowed(policy, level, host)
        if verdict == false {
            throw EngineError.denied("\(host) is on the browser deny list (\(Config.policyPath())).")
        }
        if host.unicodeScalars.contains("*") {
            throw EngineError.denied("Browser access is not allowed: a page whose host contains '*' cannot be "
                + "approved or driven.")
        }
        if verdict == true { return host }
        if policy.mode == "ask", !host.isEmpty {
            try ask(&policy, ["kind": level, "host": host], what: "\(browserVerbs[level] ?? level) \(host)",
                    key: approvalKey(level, host))
            return host
        }
        throw EngineError.denied(browserRefusal(level, host))
    }

    /// (the tabs whose page may be read without asking, how many others were left out)
    static func readableTabs(_ policy: Policy, _ tabs: [[String: Any]]) -> (shown: [[String: Any]], hidden: Int) {
        guard browserEnabled(policy) else { return ([], tabs.count) }
        let approvals = Approvals.load()
        let shown = tabs.filter { browserAllowed(policy, "read", urlHost($0["url"]), approvals: approvals) == true }
        return (shown, tabs.count - shown.count)
    }

    static func browserRefusal(_ level: String, _ host: String) -> String {
        let path = Config.policyPath()
        if host.isEmpty {
            return "Browser access to this tab is not allowed: it is not an http(s) page, "
                + "so only \"mode\": \"open\" in \(path) permits it."
        }
        return "Browser access is not allowed: \(host) is not on the browser \(level) list.\n"
            + "  Add \(PythonText.repr(host)) to \"browser\" -> \"\(level)\" in \(path), or switch \"mode\" to "
            + "\"ask\" to be asked each time."
    }
}
