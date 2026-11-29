import Darwin
import Foundation

/// An application bundle on the caller's process chain.
public struct HostApp: Equatable {
    public let path: String
    public let bundleID: String
    public let name: String

    public init(path: String, bundleID: String, name: String) {
        self.path = path
        self.bundleID = bundleID
        self.name = name
    }
}

/// The apps an agent runs in. Its own permission prompts are shown there, so an agent
/// that could drive one could approve itself: Computer Use never drives them, whatever
/// the policy and the approvals say.
///
/// Two ways an app is one of them: it is on a fixed list, or the caller's process
/// chain runs through it. The second is only as good as the chain, so a chain that
/// cannot be followed to its root is "unknown", never "no host".
enum Hosts {
    /// More steps than there are process ids: a walk that long is not a chain.
    static let maxSteps = 100_000
    /// A process can end while the walk is on its way to it, and the walk then meets a
    /// pid nobody has. Read again a moment later, the chain no longer goes through it.
    static let attempts = 3
    static let pause: useconds_t = 2_000

    /// Apps made to run agents in, and terminals. Editors and IDEs are absent on
    /// purpose: they are ordinary targets, and are found on the chain when they do
    /// host the caller. An identifier that goes on from one of these with a dot (a
    /// helper of the same app) counts as that app.
    static let known: [String: String] = [
        "com.anthropic.claudefordesktop": "Claude",
        "com.anthropic.claude-code": "Claude Code",
        "com.openai.codex": "Codex",
        "ai.opencode.desktop": "OpenCode",
        "com.electron.factory": "Factory",
        "com.nousresearch.hermes": "Hermes",
        "com.deepseek.dsh": "DeepSeek Harness",
        "com.apple.Terminal": "Terminal",
        "com.googlecode.iterm2": "iTerm2",
        "com.mitchellh.ghostty": "Ghostty",
        "dev.warp.Warp-Stable": "Warp",
        "dev.warp.Warp-Preview": "Warp",
        "com.github.wez.wezterm": "WezTerm",
        "org.alacritty": "Alacritty",
        "io.alacritty": "Alacritty",
        "net.kovidgoyal.kitty": "kitty",
        "co.zeit.hyper": "Hyper",
        "com.raphaelamorim.rio": "Rio",
        "dev.commandline.waveterm": "Wave",
    ]

    /// Parent pid from `sysctl` and executable path from `proc_pidpath`, read
    /// independently so a process whose path cannot be read (e.g. root's `login`)
    /// does not stop the walk to its parent.
    static let realLookup: (Int32) -> (parent: Int32, path: String?)? = { pid in
        guard pid > 0 else { return nil }
        var mib: [Int32] = [CTL_KERN, KERN_PROC, KERN_PROC_PID, pid]
        var info = kinfo_proc()
        var size = MemoryLayout<kinfo_proc>.size
        guard sysctl(&mib, 4, &info, &size, nil, 0) == 0,
              size == MemoryLayout<kinfo_proc>.size else { return nil }
        var buffer = [CChar](repeating: 0, count: 4096)
        let length = proc_pidpath(pid, &buffer, UInt32(buffer.count))
        let executable = length > 0 ? String(cString: buffer) : nil
        return (parent: info.kp_eproc.e_ppid, path: executable)
    }

    /// Seam for tests and `--debug-dump host-decide`, which never inspect real processes.
    static var lookup: (Int32) -> (parent: Int32, path: String?)? = realLookup

    /// `CFBundleIdentifier` from `<bundle>/Contents/Info.plist`, or nil when unreadable.
    static let realIdentifier: (String) -> String? = { bundle in
        guard let data = FileManager.default.contents(atPath: Config.join(bundle, "Contents/Info.plist")),
              let plist = try? PropertyListSerialization.propertyList(from: data, format: nil) as? [String: Any],
              let id = plist["CFBundleIdentifier"] as? String, !id.isEmpty
        else { return nil }
        return id
    }

    /// Seam for reading a bundle's `CFBundleIdentifier`.
    static var identifier: (String) -> String? = realIdentifier

    /// Every application bundle `executable` is in, innermost first: each path
    /// component that ends in `.app` (in any case) and has something after it. A
    /// helper inside an app is in two, and both host whatever it starts.
    static func bundles(containing executable: String) -> [String] {
        guard PythonText.hasPrefix(executable, "/") else { return [] }
        let parts = PythonText.split(executable, on: "/", omittingEmptySubsequences: true)
        var found: [String] = []
        for index in parts.indices.dropLast() where isAppComponent(parts[index]) {
            found.append("/" + parts[0...index].joined(separator: "/"))
        }
        return found.reversed()
    }

    private static func isAppComponent(_ component: String) -> Bool {
        let scalars = Array(component.unicodeScalars)
        guard scalars.count > 4 else { return false }
        let base = scalars.count - 4
        let dot = scalars[base]
        let a = scalars[base + 1]
        let p1 = scalars[base + 2]
        let p2 = scalars[base + 3]
        return dot == "."
            && (a == "a" || a == "A")
            && (p1 == "p" || p1 == "P")
            && (p2 == "p" || p2 == "P")
    }

    /// The application bundles `pid` and its ancestors run from, nearest first, each
    /// once. nil when the chain cannot be followed to its root.
    static func ancestors(of pid: Int32) -> [HostApp]? {
        for attempt in 0..<attempts {
            if attempt > 0 { usleep(pause) }
            if let found = walk(from: pid) { return found }
        }
        return nil
    }

    private static func walk(from pid: Int32) -> [HostApp]? {
        guard pid > 0 else { return nil }
        var found: [HostApp] = []
        var bundlesSeen: Set<[Unicode.Scalar]> = []
        var pidsSeen: Set<Int32> = []
        var current = pid
        while current > 1 {
            guard pidsSeen.count < maxSteps, pidsSeen.insert(current).inserted,
                  let process = lookup(current) else { return nil }
            // A process whose path cannot be read is in no bundle that can be named;
            // its parent is still looked at.
            for app in bundles(containing: process.path ?? "")
            where bundlesSeen.insert(Array(folded(app).unicodeScalars)).inserted {
                found.append(HostApp(path: app, bundleID: identifier(app) ?? "",
                                     name: String(PosixPath.basename(app).unicodeScalars.dropLast(4))))
            }
            current = process.parent
        }
        // Every chain ends at launchd. One that ends anywhere else was not followed.
        return current == 1 ? found : nil
    }

    /// Why `target` must never be driven, or nil: it hosts the caller (`hosting`), or
    /// it is on the list.
    ///
    /// A host is known by its identifier, by its path, and by what the caller typed;
    /// never by its name, which is not the same in a folder, a menu bar and a mouth.
    /// Case and Unicode form are put aside throughout: taking two spellings for one
    /// app only refuses more.
    static func refusal(_ target: Target, _ app: String, hosts: [HostApp]) -> (name: String, hosting: Bool)? {
        let path = target.appPath ?? ""
        for host in hosts {
            if same(host.bundleID, target.bundleID) || same(host.bundleID, app)
                || samePath(host.path, path) || (PythonText.hasPrefix(app, "/") && samePath(host.path, app)) {
                return (name: host.name, hosting: true)
            }
        }
        for candidate in [target.bundleID, app] where !candidate.isEmpty {
            let asked = folded(candidate)
            let match = known.first { entry in
                let listed = folded(entry.key)
                return PythonText.equals(asked, listed) || PythonText.hasPrefix(asked, listed + ".")
            }
            if let match { return (name: match.value, hosting: false) }
        }
        return nil
    }

    /// What stands in the way of driving `target` for a caller hosted by `hosts`, in
    /// the words `Authorization.authorize` refuses with; nil when nothing does.
    /// `hosts` is nil when the caller's chain could not be followed.
    static func objection(to target: Target, typed app: String, hosts: [HostApp]?)
        -> (name: String?, hosting: Bool?, message: String)? {
        guard let hosts else { return (nil, nil, untraceable) }
        if let found = refusal(target, app, hosts: hosts) {
            return (found.name, found.hosting, message(for: target, hosting: found.hosting))
        }
        // With neither an identifier nor a path there is nothing to hold against the
        // caller's hosts, and so no telling that this is not one of them.
        if !hosts.isEmpty, target.bundleID.isEmpty, (target.appPath ?? "").isEmpty {
            return (nil, nil, "\(target.displayName) came back from the service with neither an identifier nor a path, "
                + "so Computer Use cannot tell it from the app the agent runs in and does not drive it.")
        }
        return nil
    }

    /// What `objection` says of an app `refusal` names.
    static func message(for target: Target, hosting: Bool) -> String {
        hosting
            ? "\(target.displayName) hosts the agent that is asking, so Computer Use never drives it. "
                + "No policy or approval changes that."
            : "\(target.displayName) is an app agents run in, so Computer Use never drives it. "
                + "No policy or approval changes that."
    }

    /// And what it says when the caller's chain could not be followed: any app might
    /// then be the one the agent runs in.
    static let untraceable = "Computer Use could not find out which app this call was made from, "
        + "so it drives nothing. No policy or approval changes that."

    private static func folded(_ text: String) -> String {
        PythonText.lower(text.decomposedStringWithCanonicalMapping)
    }

    /// Two spellings of one name; an empty one is nobody's.
    private static func same(_ one: String, _ other: String) -> Bool {
        !one.isEmpty && !other.isEmpty && PythonText.equals(folded(one), folded(other))
    }

    private static func samePath(_ one: String, _ other: String) -> Bool {
        !one.isEmpty && !other.isEmpty && PythonText.equals(canonical(one), canonical(other))
    }

    /// `path` with its links followed and no slash at its end.
    private static func canonical(_ path: String) -> String {
        var resolved = PosixPath.real(path)
        while resolved.unicodeScalars.count > 1, PythonText.hasSuffix(resolved, "/") {
            resolved = String(resolved.unicodeScalars.dropLast())
        }
        return folded(resolved)
    }
}
