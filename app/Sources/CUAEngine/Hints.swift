import Foundation

/// What to do about the failures whose way out is known, each one measured
/// (FINDINGS.md). A row is found by a piece of the service's own wording, with ASCII
/// letters lowercased. A code alone is a needle only where it means one thing:
/// -10005 comes with an off-screen click, a stale index and a timeout alike.
enum Hints {
    enum Next {
        case none
        case state
        case call(String)
    }

    struct Entry {
        let needles: [String]
        let hint: String
        let next: Next
    }

    /// Checked in order; the first match wins.
    static let table: [Entry] = [
        Entry(needles: ["cannotclickoffscreenelement"],
              hint: "That element is outside the visible part of the window. Click it by its x and y in the screenshot instead of by element_index.",
              next: .state),
        Entry(needles: ["is an invalid element id"],
              hint: "No element has that index now. Indices change with every read: read the state and use one from that answer.",
              next: .state),
        Entry(needles: ["frontmostapplicationchanged"],
              hint: "Another app came to the front while this ran. Call focus_app for this app, then read its state before acting again.",
              next: .none),
        Entry(needles: ["invalid app:"],
              hint: "No app matched that name. Use a bundle identifier from list_apps.",
              next: .call("list_apps")),
        Entry(needles: ["keypressincludednononmodifierkeys"],
              hint: "A key press needs one key that is not a modifier, as in super+a.",
              next: .none),
        Entry(needles: ["keynotfound"],
              hint: "The service does not know that key name. Names are xdotool's: Shift_L, not Shift.",
              next: .none),
        Entry(needles: ["-10009", "permissions are not granted"],
              hint: "The service lacks Accessibility or Screen Recording permission. Only the user can grant them, in System Settings: tell them.",
              next: .none),
        Entry(needles: ["node_repl exited before answering"],
              hint: "The action may have been carried out before the connection was lost. Read the state before doing it again.",
              next: .state),
        Entry(needles: ["codex app-server exited"],
              hint: "The service could not start its helper. Have `cua --preflight` run and report what it says.",
              next: .call("computer_use_status")),
    ]

    /// The `Hint:` (and optional `Next:`) lines to append to a failed call's message,
    /// or nil when no entry matches or the message already ends with a hint from `table`.
    static func text(for message: String, app: Any?) -> String? {
        guard !alreadyHinted(message) else { return nil }
        let lowered = asciiLower(message)
        guard let matched = table.first(where: { entry in
            entry.needles.contains { StateText.find(lowered, Array($0.unicodeScalars)) != nil }
        }) else { return nil }
        var out = "Hint: \(matched.hint)"
        if let next = nextLine(for: matched.next, app: app) { out += "\nNext: \(next)" }
        return out
    }

    private static func nextLine(for next: Next, app: Any?) -> String? {
        switch next {
        case .none:
            return nil
        case .call(let tool):
            return "\(tool) \(JSON.dumps([String: Any](), ensureASCII: true))"
        case .state:
            guard case .string(let name) = JSON.kind(app), !PythonText.strip(name).isEmpty else { return nil }
            return "get_app_state \(JSON.dumps(["app": name], ensureASCII: true))"
        }
    }

    /// Lowercase ASCII letters only, keeping every other Unicode scalar untouched.
    private static func asciiLower(_ text: String) -> [Unicode.Scalar] {
        text.unicodeScalars.map { scalar in
            (scalar.value >= 0x41 && scalar.value <= 0x5A) ? Unicode.Scalar(scalar.value + 0x20)! : scalar
        }
    }

    /// True when `message` already ends with a hint (and any matching `Next:` line) from `table`.
    private static func alreadyHinted(_ message: String) -> Bool {
        let lines = PythonText.split(message, on: "\n")
        guard let last = lines.last else { return false }
        if table.contains(where: { PythonText.equals(last, "Hint: " + $0.hint) }) { return true }
        guard lines.count >= 2 else { return false }
        let before = lines[lines.count - 2]
        return table.contains { entry in
            guard PythonText.equals(before, "Hint: " + entry.hint) else { return false }
            switch entry.next {
            case .none: return false
            case .call(let tool): return PythonText.equals(last, "Next: \(tool) {}")
            case .state: return PythonText.hasPrefix(last, "Next: get_app_state {")
            }
        }
    }
}
