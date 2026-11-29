import Foundation

/// Self-tests for `Hosts`: which apps host a caller, the refusal in `authorize`, whose
/// hosts a service, the daemon and the HTTP transport go by, and `host-decide`.
extension SelfTest {
    static func hosts(_ scratch: String) {
        hostBundles()
        hostAncestors()
        hostRealLookup(scratch)
        hostRefusal(scratch)
        hostAuthorization(scratch)
        hostServiceAndHTTP(scratch)
        hostDaemon(scratch)
        hostDecideDump(scratch)
    }

    private static let untraceable = "Computer Use could not find out which app this call was made from, "
        + "so it drives nothing. No policy or approval changes that."

    private static func target(_ bundleID: String, _ name: String, _ path: String?) -> Target {
        Target(bundleID: bundleID, displayName: name, appPath: path, risk: nil, warning: nil)
    }

    // MARK: bundles(containing:)

    private static func hostBundles() {
        let code = "/Applications/Visual Studio Code.app"
        let helper = code + "/Contents/Frameworks/Code Helper (Plugin).app"
        check("an executable is in every .app folder above it, innermost first",
              Hosts.bundles(containing: helper + "/Contents/MacOS/Code Helper (Plugin)") == [helper, code]
                && Hosts.bundles(containing: "/Applications/Term.APP/Contents/MacOS/Term") == ["/Applications/Term.APP"]
                && Hosts.bundles(containing: "/Applications/Term.App/Contents/MacOS/Term") == ["/Applications/Term.App"]
                && Hosts.bundles(containing: "/RootApp.app/Contents/MacOS/RootApp") == ["/RootApp.app"]
                && Hosts.bundles(containing: "/Applications/Café Éditeur 2.app/Contents/MacOS/run")
                    == ["/Applications/Café Éditeur 2.app"]
                && Hosts.bundles(containing: "/a/One.app/Two.app/Three.app/x")
                    == ["/a/One.app/Two.app/Three.app", "/a/One.app/Two.app", "/a/One.app"])
        let none = ["/opt/My.app.backup/bin/tool", "/opt/x.app", "/a/b.app/", "/a/b.app///", "", "/", "/usr/bin/zsh",
                    "Applications/Foo.app/Contents/MacOS/Foo", "./Foo.app/Contents/MacOS/Foo", "/.app/Contents/MacOS/x"]
        check("and in none when nothing is inside the .app, the name only looks like one, or the path is not absolute",
              none.allSatisfy { Hosts.bundles(containing: $0).isEmpty },
              none.filter { !Hosts.bundles(containing: $0).isEmpty }.joined(separator: " "))
    }

    // MARK: ancestors(of:)

    private static func hostAncestors() {
        let kept = (Hosts.lookup, Hosts.identifier)
        defer { (Hosts.lookup, Hosts.identifier) = kept }
        typealias Table = [Int32: (parent: Int32, path: String?)]

        // As measured from an agent's shell in iTerm2: `login` is root's (no path here)
        // and iTermServer is in no bundle. Neither ends the walk.
        let iterm: Table = [
            600: (500, "/bin/zsh"),
            500: (400, "/usr/local/bin/claude"),
            400: (300, "/bin/zsh"),
            300: (200, nil),
            200: (100, "/Users/u/Library/Application Support/iTerm2/iTermServer-501"),
            100: (1, "/Applications/iTerm.app/Contents/MacOS/iTerm2"),
        ]
        Hosts.lookup = { iterm[$0] }
        Hosts.identifier = { $0 == "/Applications/iTerm.app" ? "com.googlecode.iterm2" : nil }
        let itermHosts = Hosts.ancestors(of: 600)
        check("the walk goes past a process with no path and one in no bundle, up to the terminal",
              itermHosts == [HostApp(path: "/Applications/iTerm.app", bundleID: "com.googlecode.iterm2", name: "iTerm")],
              String(describing: itermHosts))

        let code = "/Applications/Visual Studio Code.app"
        let helper = code + "/Contents/Frameworks/Code Helper (Plugin).app"
        let nested: Table = [
            300: (200, helper + "/Contents/MacOS/Code Helper (Plugin)"),
            200: (100, code + "/Contents/MacOS/Electron"),
            100: (1, "/Apps/Unnamed.app/Contents/MacOS/Unnamed"),
        ]
        Hosts.lookup = { nested[$0] }
        Hosts.identifier = { $0 == code ? "com.microsoft.VSCode" : ($0 == helper ? "com.microsoft.VSCode.helper" : nil) }
        let nestedHosts = Hosts.ancestors(of: 300)
        check("a helper, the app it is in and an app above them are three hosts: nearest first, each once, identifier or not",
              nestedHosts == [
                  HostApp(path: helper, bundleID: "com.microsoft.VSCode.helper", name: "Code Helper (Plugin)"),
                  HostApp(path: code, bundleID: "com.microsoft.VSCode", name: "Visual Studio Code"),
                  HostApp(path: "/Apps/Unnamed.app", bundleID: "", name: "Unnamed"),
              ], String(describing: nestedHosts))

        // Two hundred shells between the caller and its host do not hide the host.
        Hosts.lookup = { pid in
            guard pid >= 1000, pid <= 1200 else { return nil }
            return pid == 1000 ? (1, "/Apps/Deep.app/Contents/MacOS/Deep") : (pid - 1, "/bin/sh")
        }
        Hosts.identifier = { _ in "com.example.deep" }
        let deep = Hosts.ancestors(of: 1200)
        check("however many processes are in between, the app at the far end is found",
              deep == [HostApp(path: "/Apps/Deep.app", bundleID: "com.example.deep", name: "Deep")],
              String(describing: deep))

        // What is not a chain is unknown (nil), which is not the same as hosted by nobody ([]).
        Hosts.lookup = { pid in pid == 50 ? (50, "/Apps/Self.app/Contents/MacOS/Self") : nil }
        let selfLoop = Hosts.ancestors(of: 50)
        Hosts.lookup = { pid in
            switch pid {
            case 50: return (60, "/Apps/Alpha.app/Contents/MacOS/Alpha")
            case 60: return (50, "/Apps/Beta.app/Contents/MacOS/Beta")
            default: return nil
            }
        }
        let twoLoop = Hosts.ancestors(of: 50)
        var steps = 0
        Hosts.lookup = { pid in
            steps += 1
            return (pid == Int32.max ? 2 : pid + 1, nil)
        }
        let endless = Hosts.ancestors(of: 2)
        check("a chain that goes in a circle, or never ends, is unknown and not empty",
              selfLoop == nil && twoLoop == nil && endless == nil && steps == 300_000,
              "\(String(describing: selfLoop)) \(String(describing: twoLoop)) steps=\(steps)")

        var queried: [Int32] = []
        Hosts.lookup = { pid in
            queried.append(pid)
            switch pid {
            case 300: return (200, "/Apps/Near.app/Contents/MacOS/Near")
            case 100: return (1, "/Apps/Far.app/Contents/MacOS/Far")
            case 70: return (-5, "/Apps/Odd.app/Contents/MacOS/Odd")
            case 80: return (0, "/Apps/Top.app/Contents/MacOS/Top")
            default: return nil
            }
        }
        Hosts.identifier = { _ in "com.example.near" }
        let halfWay = Hosts.ancestors(of: 300)
        let asked = queried
        queried = []
        let zero = Hosts.ancestors(of: 0), negative = Hosts.ancestors(of: -7), launchd = Hosts.ancestors(of: 1)
        let unasked = queried.isEmpty
        let missing = Hosts.ancestors(of: 404)
        let again = queried
        let oddParent = Hosts.ancestors(of: 70), rootParent = Hosts.ancestors(of: 80)
        check("a chain that does not end at launchd is unknown, whatever was found on the way: "
                + "a process that cannot be looked up, a parent of 0 or less",
              halfWay == nil && asked == [300, 200, 300, 200, 300, 200] && missing == nil && again == [404, 404, 404]
                && zero == nil && negative == nil && unasked && launchd?.isEmpty == true
                && oddParent == nil && rootParent == nil,
              "half=\(String(describing: halfWay)) asked=\(asked) again=\(again) launchd=\(String(describing: launchd))")

        // A parent that ended while the walk was on its way to it: the kernel has since
        // given the child to launchd, and the second reading says so.
        var looks = 0
        Hosts.lookup = { pid in
            looks += 1
            return pid == 300 ? (looks == 1 ? 200 : 1, "/Apps/Near.app/Contents/MacOS/Near") : nil
        }
        let reread = Hosts.ancestors(of: 300)
        check("a parent that ends during the walk does not make the chain unknown: it is read again",
              reread == [HostApp(path: "/Apps/Near.app", bundleID: "com.example.near", name: "Near")] && looks == 3,
              "\(String(describing: reread)) looks=\(looks)")
    }

    // MARK: the real lookups

    private static func hostRealLookup(_ scratch: String) {
        // The real lookups, which the rest of the self-test runs without; nothing of
        // the answer is printed.
        let kept = (Hosts.lookup, Hosts.identifier)
        defer { (Hosts.lookup, Hosts.identifier) = kept }
        (Hosts.lookup, Hosts.identifier) = (Hosts.realLookup, Hosts.realIdentifier)
        let me = Hosts.lookup(getpid())
        let parentMatches = me?.parent == getppid()
        let pathMatches = me?.path.map { !$0.isEmpty && PosixPath.real($0) == PosixPath.real(Config.entry) } == true
        let followed = Hosts.ancestors(of: getpid()) != nil
        let bogusGone = Hosts.lookup(0) == nil && Hosts.lookup(-1) == nil && Hosts.lookup(999_999) == nil

        let fakeApp = scratch + "/RealPlistCheck.app"
        try? FileManager.default.createDirectory(atPath: fakeApp + "/Contents", withIntermediateDirectories: true)
        let plist: NSDictionary = ["CFBundleIdentifier": "com.example.realplist"]
        plist.write(toFile: fakeApp + "/Contents/Info.plist", atomically: true)
        let readID = Hosts.identifier(fakeApp)
        let missingID = Hosts.identifier(scratch + "/NoSuchBundle.app")

        check("the real lookups: this process's parent and path, its chain to the root, a bundle's identifier",
              parentMatches && pathMatches && followed && bogusGone
                && readID == "com.example.realplist" && missingID == nil,
              "parent=\(parentMatches) path=\(pathMatches) followed=\(followed) bogus=\(bogusGone) id=\(readID ?? "nil")")
    }

    // MARK: refusal(_:_:hosts:)

    private static func hostRefusal(_ scratch: String) {
        let host = HostApp(path: "/Apps/MyTerm.app", bundleID: "com.example.MyTerm", name: "MyTerm")

        let rID = Hosts.refusal(target("COM.EXAMPLE.MYTERM", "MyTerm", "/Elsewhere/Other.app"), "Other", hosts: [host])
        check("a host is known by its identifier, in any case",
              rID?.name == "MyTerm" && rID?.hosting == true, String(describing: rID))

        let rPath = Hosts.refusal(target("com.example.different", "MyTerm", "/apps/myterm.app/"), "Different", hosts: [host])
        check("by its path, when the identifier is another",
              rPath?.name == "MyTerm" && rPath?.hosting == true, String(describing: rPath))

        // Simulator is inside Xcode, and is not Xcode. An app the caller does run
        // through is on the chain itself: `ancestors` lists every bundle.
        let inside = target("com.example.sim", "Sim", "/Apps/MyTerm.app/Contents/Developer/Applications/Sim.app")
        let beside = target("com.example.other", "Other", "/Apps/MyTerm.app2/Other.app")
        check("an app that only lies inside the host's bundle, or beside it under a longer name, is not the host",
              Hosts.refusal(inside, "Sim", hosts: [host]) == nil && Hosts.refusal(beside, "Other", hosts: [host]) == nil)

        let symDir = scratch + "/host-links"
        let realBundle = symDir + "/ActualHost.app"
        let linkBundle = symDir + "/AliasHost.app"
        try? FileManager.default.createDirectory(atPath: realBundle, withIntermediateDirectories: true)
        try? FileManager.default.createSymbolicLink(atPath: linkBundle, withDestinationPath: "ActualHost.app")
        let symHost = HostApp(path: realBundle, bundleID: "", name: "ActualHost")
        let rSym = Hosts.refusal(target("", "AliasHost", linkBundle + "/"), "AliasHost", hosts: [symHost])
        check("by its path through a symbolic link",
              rSym?.name == "ActualHost" && rSym?.hosting == true, String(describing: rSym))

        let elsewhere = target("com.example.unrelated", "Unrelated", "/Elsewhere/Unrelated.app")
        let rTyped = Hosts.refusal(elsewhere, "COM.EXAMPLE.MYTERM", hosts: [host])
        let rTypedPath = Hosts.refusal(elsewhere, "/apps/MYTERM.app/", hosts: [host])
        check("by what the caller typed, identifier or path, whatever the service made of it",
              rTyped?.hosting == true && rTypedPath?.hosting == true,
              "\(String(describing: rTyped)) \(String(describing: rTypedPath))")

        // Names are not compared: the folder is iTerm.app and the app calls itself iTerm2.
        // A target that has nothing but a name can therefore not be cleared, and is not
        // driven for a caller who has a host; with an identity of its own a namesake is.
        let nameless = target("", "Some Tool", nil)
        let namesake = target("com.example.namesake", "MyTerm", "/Elsewhere/MyTerm.app")
        let unplaced = Hosts.objection(to: nameless, typed: "Some Tool", hosts: [host])
        check("a target with neither identifier nor path cannot be told from the host and is not driven; "
                + "for a caller with no host it is, and so is a namesake with an identity of its own",
              unplaced?.message == "Some Tool came back from the service with neither an identifier nor a path, "
                + "so Computer Use cannot tell it from the app the agent runs in and does not drive it."
                && unplaced?.name == nil && unplaced?.hosting == nil
                && Hosts.objection(to: nameless, typed: "Some Tool", hosts: []) == nil
                && Hosts.objection(to: target("", "Some Tool", "/Apps/Some Tool"), typed: "x", hosts: [host]) == nil
                && Hosts.objection(to: namesake, typed: "MyTerm", hosts: [host]) == nil
                && Hosts.objection(to: target("", "MyTerm", nil), typed: "com.example.myterm", hosts: [host])?.hosting == true,
              String(describing: unplaced))

        let unrelated = target("com.apple.TextEdit", "TextEdit", "/System/Applications/TextEdit.app")
        let emptyHost = HostApp(path: "/Apps/NoID.app", bundleID: "", name: "NoID")
        check("another app is not refused, and nothing is the same as an empty identifier, path or name",
              Hosts.refusal(unrelated, "TextEdit", hosts: [host, emptyHost]) == nil
                && Hosts.refusal(target("", "OtherPath", "/Apps/OtherPath.app"), "", hosts: [emptyHost]) == nil
                && Hosts.refusal(target("", "", nil), "", hosts: [emptyHost, HostApp(path: "", bundleID: "", name: "")]) == nil)

        // Two spellings of one name are one app: taking them for one only refuses more.
        let composed = HostApp(path: "/Apps/Caf\u{00E9}.app", bundleID: "com.example.caf\u{00E9}", name: "Caf\u{00E9}")
        let byForm = Hosts.refusal(target("com.example.cafe\u{0301}", "Cafe", nil), "x", hosts: [composed])
        let byPathForm = Hosts.refusal(target("", "Cafe", "/Apps/CAFE\u{0301}.app"), "x",
                                       hosts: [HostApp(path: composed.path, bundleID: "", name: composed.name)])
        let sigmaHost = HostApp(path: "/Apps/Greek.app", bundleID: "com.example.\u{039F}\u{0394}\u{039F}\u{03A3}", name: "Greek")
        let bySigma = Hosts.refusal(target("com.example.\u{03BF}\u{03B4}\u{03BF}\u{03C2}", "Greek", nil), "x", hosts: [sigmaHost])
        check("case and Unicode form are put aside: composed or decomposed, capital or small, it is the same app",
              byForm?.hosting == true && byPathForm?.hosting == true && bySigma?.hosting == true,
              "\(String(describing: byForm)) \(String(describing: byPathForm)) \(String(describing: bySigma))")

        let ghosttyHost = HostApp(path: "/Applications/Ghostty.app", bundleID: "com.mitchellh.ghostty", name: "MyGhostty")
        let ghosttyTarget = target("com.mitchellh.ghostty", "Ghostty", "/Applications/Ghostty.app")
        let rBoth = Hosts.refusal(ghosttyTarget, "Ghostty", hosts: [ghosttyHost])
        check("an app that hosts the caller and is on the list is refused as the host",
              rBoth?.name == "MyGhostty" && rBoth?.hosting == true, String(describing: rBoth))

        // The list, with no chain at all: three by themselves, then the whole table.
        let claude = Hosts.refusal(target("com.anthropic.claudefordesktop", "Claude", nil), "Claude", hosts: [])
        let ghostty = Hosts.refusal(ghosttyTarget, "Ghostty", hosts: [])
        let kitty = Hosts.refusal(target("net.kovidgoyal.kitty", "kitty", nil), "kitty", hosts: [])
        let typedKnown = Hosts.refusal(target("", "MyTerm", nil), "DEV.WARP.WARP-STABLE", hosts: [])
        let sameDisplayName = Hosts.refusal(target("com.example.claude-notes", "Claude", "/Applications/Claude.app"),
                                            "Claude", hosts: [])
        let helperOfKnown = Hosts.refusal(target("com.anthropic.claudefordesktop.helper", "Claude Helper", nil), "x", hosts: [])
        let longerName = Hosts.refusal(target("com.anthropic.claudefordesktopx", "Other", nil), "x", hosts: [])
        let shorterName = Hosts.refusal(target("com.anthropic", "Other", nil), "com.anthropic.claude", hosts: [])
        let expectedKnown: [(String, String)] = [
            ("com.anthropic.claudefordesktop", "Claude"),
            ("com.anthropic.claude-code", "Claude Code"),
            ("com.openai.codex", "Codex"),
            ("ai.opencode.desktop", "OpenCode"),
            ("com.electron.factory", "Factory"),
            ("com.nousresearch.hermes", "Hermes"),
            ("com.deepseek.dsh", "DeepSeek Harness"),
            ("com.apple.Terminal", "Terminal"),
            ("com.googlecode.iterm2", "iTerm2"),
            ("com.mitchellh.ghostty", "Ghostty"),
            ("dev.warp.Warp-Stable", "Warp"),
            ("dev.warp.Warp-Preview", "Warp"),
            ("com.github.wez.wezterm", "WezTerm"),
            ("org.alacritty", "Alacritty"),
            ("io.alacritty", "Alacritty"),
            ("net.kovidgoyal.kitty", "kitty"),
            ("co.zeit.hyper", "Hyper"),
            ("com.raphaelamorim.rio", "Rio"),
            ("dev.commandline.waveterm", "Wave"),
        ]
        let tableExact = Hosts.known.count == expectedKnown.count && expectedKnown.allSatisfy { id, name in
            let r = Hosts.refusal(target(id, name, nil), name, hosts: [])
            return Hosts.known[id] == name && r?.name == name && r?.hosting == false
        }
        check("the apps on the list are refused with no chain at all: in any case, by what was typed, never by display name",
              claude?.name == "Claude" && claude?.hosting == false
                && ghostty?.name == "Ghostty" && ghostty?.hosting == false
                && kitty?.name == "kitty" && kitty?.hosting == false
                && typedKnown?.name == "Warp" && typedKnown?.hosting == false
                && sameDisplayName == nil && tableExact,
              "claude=\(String(describing: claude)) sameName=\(String(describing: sameDisplayName)) exact=\(tableExact)")
        check("an identifier that goes on from a listed one with a dot is that app's; a longer or a shorter word is not",
              helperOfKnown?.name == "Claude" && helperOfKnown?.hosting == false && longerName == nil && shorterName == nil,
              "\(String(describing: helperOfKnown)) \(String(describing: longerName)) \(String(describing: shorterName))")
    }

    // MARK: Authorization.authorize

    private static func hostAuthorization(_ scratch: String) {
        defer {
            DebugDump.noDialog()
            try? FileManager.default.removeItem(atPath: Config.approvalsPath())
            try? FileManager.default.removeItem(atPath: ApprovalLock.path)
        }
        let hosts = [HostApp(path: "/Applications/Cursor.app", bundleID: "com.todesktop.cursor", name: "Cursor")]
        let hostingTarget = target("com.todesktop.cursor", "Cursor", "/Applications/Cursor.app")
        let knownTarget = target("com.mitchellh.ghostty", "Ghostty", "/Applications/Ghostty.app")
        let ordinaryTarget = target("com.apple.TextEdit", "TextEdit", "/System/Applications/TextEdit.app")
        let consoleTarget = target(Config.consoleBundleID, "CUA Console", "/Applications/CUA Console.app")

        let wantHosting = "Cursor hosts the agent that is asking, so Computer Use never drives it. "
            + "No policy or approval changes that."
        let wantKnown = "Ghostty is an app agents run in, so Computer Use never drives it. "
            + "No policy or approval changes that."
        let wantConsole = "CUA Console is where the user edits what Computer Use may do, "
            + "so Computer Use never drives it. No policy or approval changes that."

        let later = Date().timeIntervalSince1970 + 600
        try? JSON.dumps([
            "com.todesktop.cursor": ["until": later],
            "com.mitchellh.ghostty": ["until": later],
            "com.apple.TextEdit": ["until": later],
        ]).write(toFile: Config.approvalsPath(), atomically: true, encoding: .utf8)

        var asks = 0
        Dialog.consoleBundles = { [] }
        Dialog.systemDialog = { _, _, _ in asks += 1; return .always }

        func makePolicy(_ stored: [String: Any]) -> Policy {
            var p = (try? Policy.from(stored)) ?? Policy()
            for bundle in ["com.todesktop.cursor", "com.mitchellh.ghostty", "com.apple.TextEdit"] {
                p.sessionApprovals[bundle] = "accepted"
            }
            return p
        }
        func reason(_ stored: [String: Any], _ target: Target, _ app: String, _ hosts: [HostApp]?) -> String? {
            var p = makePolicy(stored)
            return denial { try Authorization.authorize(&p, target, app, hosts: hosts) }
        }

        let everyWay: [[String: Any]] = [
            ["mode": "open"],
            ["mode": "allowlist", "allow": ["com.todesktop.cursor", "Cursor", "com.mitchellh.ghostty", "Ghostty",
                                            "com.apple.TextEdit", "TextEdit"]],
            ["mode": "ask"],
            ["mode": "open", "allow": ["Cursor", "Ghostty", "TextEdit"],
             "deny": ["com.todesktop.cursor", "Cursor", "com.mitchellh.ghostty", "Ghostty", "TextEdit"]],
        ]
        let hostingAll = everyWay.allSatisfy { reason($0, hostingTarget, "Cursor", hosts) == wantHosting }
        let knownAll = everyWay.allSatisfy { reason($0, knownTarget, "Ghostty", hosts) == wantKnown }
        check("open mode, the allow list, an approval on file and one in memory open neither a host nor a listed app; "
                + "nobody is asked, and the deny list's words give way to these",
              hostingAll && knownAll && asks == 0, "hosting=\(hostingAll) known=\(knownAll) asks=\(asks)")

        // Nobody could tell where the call comes from: any app may be the one the agent
        // runs in, so none is driven.
        let blindAll = everyWay.allSatisfy { reason($0, ordinaryTarget, "TextEdit", nil) == untraceable }
        check("when the caller's chain is unknown no app is driven, whatever the policy, and nobody is asked",
              blindAll && reason(["mode": "open"], consoleTarget, "CUA Console", nil) == wantConsole && asks == 0,
              "blind=\(blindAll) asks=\(asks)")

        // A target that is a name and nothing else cannot be cleared of being the host.
        let nameless = target("", "Ghost", nil)
        var openNobody = (try? Policy.from(["mode": "open"])) ?? Policy()
        let namelessAll = everyWay.allSatisfy {
            reason($0, nameless, "Ghost", hosts) == "Ghost came back from the service with neither an identifier nor a path, "
                + "so Computer Use cannot tell it from the app the agent runs in and does not drive it."
        }
        check("for a caller with a host, a target with neither identifier nor path is not driven; for one with none it is",
              namelessAll && (try? Authorization.authorize(&openNobody, nameless, "Ghost", hosts: [])) == "Ghost" && asks == 0,
              "nameless=\(namelessAll) asks=\(asks)")

        var openOrdinary = (try? Policy.from(["mode": "open"])) ?? Policy()
        var allowOrdinary = (try? Policy.from(["mode": "allowlist", "allow": ["TextEdit"]])) ?? Policy()
        var askOrdinary = (try? Policy.from(["mode": "ask", "approvals": ["persist": false]])) ?? Policy()
        try? FileManager.default.removeItem(atPath: Config.approvalsPath())
        let g1 = try? Authorization.authorize(&openOrdinary, ordinaryTarget, "TextEdit", hosts: hosts)
        let g2 = try? Authorization.authorize(&allowOrdinary, ordinaryTarget, "TextEdit", hosts: hosts)
        let g3 = try? Authorization.authorize(&askOrdinary, ordinaryTarget, "TextEdit", hosts: hosts)
        check("an ordinary app under the same policies is driven as before, and asked about in ask mode",
              g1 == "/System/Applications/TextEdit.app" && g2 == "/System/Applications/TextEdit.app"
                && g3 == "/System/Applications/TextEdit.app" && asks == 1,
              "g1=\(g1 ?? "nil") g2=\(g2 ?? "nil") g3=\(g3 ?? "nil") asks=\(asks)")

        let consoleHosts = [HostApp(path: "/Applications/CUA Console.app", bundleID: Config.consoleBundleID, name: "CUA Console")]
        check("the console app is refused in its own words, also when it is on the caller's chain",
              reason(["mode": "open", "allow": [Config.consoleBundleID]], consoleTarget, "CUA Console", consoleHosts) == wantConsole)

        try? JSON.dumps(["pid": Int(getppid()), "until": later])
            .write(toFile: ApprovalLock.path, atomically: true, encoding: .utf8)
        let wantPending = "An approval dialog is waiting for the user; nothing runs until it is "
            + "answered. Wait for the user instead of retrying."
        let pending = [reason(["mode": "open"], hostingTarget, "Cursor", hosts), reason(["mode": "open"], knownTarget, "Ghostty", hosts),
                       reason(["mode": "open"], ordinaryTarget, "TextEdit", nil)]
        check("while an approval dialog is open that is what is said first",
              pending.allSatisfy { $0 == wantPending }, pending.map { $0 ?? "(granted)" }.joined(separator: " | "))
    }

    // MARK: whose hosts a service goes by

    private static func hostServiceAndHTTP(_ scratch: String) {
        let kept = (Hosts.lookup, Hosts.identifier, Service.opener)
        let auditPath = scratch + "/host-audit.jsonl"
        defer {
            (Hosts.lookup, Hosts.identifier, Service.opener) = kept
            try? FileManager.default.removeItem(atPath: Config.policyPath())
            try? FileManager.default.removeItem(atPath: auditPath)
        }
        let secretExec = "/SecretFolder/AgentIDE.app/Contents/MacOS/AgentIDE"
        let myPID = getpid()
        var lookups = 0
        var readable = true
        Hosts.lookup = { pid in
            lookups += 1
            return readable && pid == myPID ? (1, secretExec) : nil
        }
        Hosts.identifier = { $0 == "/SecretFolder/AgentIDE.app" ? "com.example.agentide" : nil }
        var opened = 0
        Service.opener = { _, _ in
            opened += 1
            return .finished(Shell.Result(status: 0, out: "", err: ""))
        }

        try? JSON.dumps(["mode": "open", "screenshots": "off", "audit": ["path": auditPath]])
            .write(toFile: Config.policyPath(), atomically: true, encoding: .utf8)

        var logged: [String] = []
        guard let stdioService = try? Service(log: { logged.append($0) }),
              let blindService = try? Service(log: { logged.append($0) }),
              let httpService = try? CommandLineTool.makeHTTPService(screenshots: nil, log: { logged.append($0) })
        else {
            check("services for the host checks are made", false)
            return
        }

        var sent: [String] = []
        for service in [stdioService, blindService, httpService] {
            service.transport = { type, payload, _ in
                sent.append(type)
                guard type == Authorization.policyRequest else { return ["ok": true, "result": NSNull()] }
                let found: [String: Any]
                switch (payload["app"] as? String) ?? "" {
                case "AgentIDE":
                    found = ["bundleIdentifier": "com.example.agentide", "displayName": "AgentIDE",
                             "appPath": "/SecretFolder/AgentIDE.app"]
                case "Claude":
                    found = ["bundleIdentifier": "com.anthropic.claudefordesktop", "displayName": "Claude",
                             "appPath": "/Applications/Claude.app"]
                default:
                    found = ["bundleIdentifier": "com.apple.TextEdit", "displayName": "TextEdit",
                             "appPath": "/System/Applications/TextEdit.app"]
                }
                return ["ok": true, "result": ["decision": "allowed", "target": found] as [String: Any]]
            }
        }
        func words(_ answer: [String: Any]) -> String {
            ((answer["content"] as? [[String: Any]])?.first?["text"] as? String) ?? ""
        }
        let wantHosting = "AgentIDE hosts the agent that is asking, so Computer Use never drives it. "
            + "No policy or approval changes that."

        // Over HTTP the caller is not a process of this Mac: no chain is walked, the
        // app this server runs in is nobody's host, and the list still holds.
        let httpHosts = httpService.hosts
        let httpLocal = httpService.handleToolCall("click", ["app": "AgentIDE", "element_index": 1])
        let httpKnown = httpService.handleToolCall("click", ["app": "Claude", "element_index": 1])
        check("a service made the way --http makes it walks no chain, and still refuses the apps on the list",
              httpHosts?.isEmpty == true && lookups == 0
                && !JSON.truthy(httpLocal["isError"]) && JSON.truthy(httpKnown["isError"])
                && words(httpKnown) == "Claude is an app agents run in, so Computer Use never drives it. "
                    + "No policy or approval changes that.",
              "hosts=\(String(describing: httpHosts)) lookups=\(lookups) text=\(words(httpKnown))")

        // A service for this process's own caller: its chain, read once.
        sent = []
        let refusedOnce = stdioService.handleToolCall("click", ["app": "AgentIDE", "element_index": 1])
        let refusedTwice = stdioService.handleToolCall("get_app_state", ["app": "AgentIDE"])
        let sentForRefused = sent
        let allowed = stdioService.handleToolCall("click", ["app": "TextEdit", "element_index": 1])
        let auditRaw = Files.text(auditPath) ?? ""
        check("a service for this process's caller reads its own chain once, refuses the app on it, "
                + "and puts neither pids nor process paths into its log or the audit",
              stdioService.hosts == [HostApp(path: "/SecretFolder/AgentIDE.app", bundleID: "com.example.agentide", name: "AgentIDE")]
                && lookups == 1
                && JSON.truthy(refusedOnce["isError"]) && words(refusedOnce) == wantHosting && words(refusedTwice) == wantHosting
                && sentForRefused == [Authorization.policyRequest, Authorization.policyRequest]
                && !JSON.truthy(allowed["isError"])
                && !auditRaw.contains("SecretFolder") && !auditRaw.contains("\(myPID)")
                && !logged.joined(separator: "\n").contains("SecretFolder"),
              "lookups=\(lookups) sent=\(sentForRefused) text=\(words(refusedOnce))")

        // Every tool that names an app stops at the same place: nothing but the question
        // about the app reaches the service, and nothing is opened.
        let appTools = Catalogue.tools.filter {
            (($0["inputSchema"] as? [String: Any])?["properties"] as? [String: Any])?["app"] != nil
        }.compactMap { $0["name"] as? String }
        sent = []
        opened = 0
        let stopped = appTools.filter { name in
            let before = sent.count
            let answer = stdioService.handleToolCall(name, ["app": "AgentIDE"])
            return JSON.truthy(answer["isError"]) && sent[before...].allSatisfy { $0 == Authorization.policyRequest }
        }
        let exact = ["focus_app": ["app": "AgentIDE"],
                     "type_text": ["app": "AgentIDE", "text": "x"],
                     "press_key": ["app": "AgentIDE", "key": "Return"]] as [String: [String: Any]]
        check("every tool that names an app refuses the host before anything is read, done or opened",
              appTools.count >= 11 && stopped == appTools && opened == 0
                && exact.allSatisfy { words(stdioService.handleToolCall($0.key, $0.value)) == wantHosting }
                && sent.allSatisfy { $0 == Authorization.policyRequest } && opened == 0,
              "tools=\(appTools.count) not stopped: \(appTools.filter { !stopped.contains($0) })")

        // A chain that cannot be read is no licence: nothing is driven, and the service
        // looks again at the next call instead of keeping the failure.
        readable = false
        sent = []
        let blind = blindService.handleToolCall("click", ["app": "TextEdit", "element_index": 1])
        let sentBlind = sent
        readable = true
        let seeing = blindService.handleToolCall("click", ["app": "TextEdit", "element_index": 1])
        check("a service that cannot follow its own chain drives nothing, and looks again at the next call",
              JSON.truthy(blind["isError"]) && words(blind) == untraceable && sentBlind == [Authorization.policyRequest]
                && !JSON.truthy(seeing["isError"]),
              "blind=\(words(blind)) sent=\(sentBlind) then=\(words(seeing))")
    }

    // MARK: the daemon: each request by its sender's chain

    private static func hostDaemon(_ scratch: String) {
        let kept = (Hosts.lookup, Hosts.identifier, Connection.peerPIDReader)
        defer {
            (Hosts.lookup, Hosts.identifier, Connection.peerPIDReader) = kept
            _ = Daemon.stop()
            setenv("CUA_DAEMON_IDLE", "30", 1)
            try? FileManager.default.removeItem(atPath: Config.policyPath())
        }
        let pairSocket = scratch + "/peerpid.sock"
        guard Connection.address(pairSocket) != nil, Connection.address(Daemon.socketPath()) != nil else {
            Terminal.out("SKIP the daemon and its callers' hosts: the scratch folder is too deep for a unix socket")
            return
        }
        unlink(pairSocket)
        let listener = Connection.with(pairSocket) { bind($0, $1, $2) }
        defer {
            if let listener { Darwin.close(listener) }
            unlink(pairSocket)
        }
        guard let listener, Darwin.listen(listener, 2) == 0,
              let clientFD = Connection.with(pairSocket, { Darwin.connect($0, $1, $2) }) else {
            check("a unix socket in the scratch folder connects", false)
            return
        }
        let acceptedFD = accept(listener, nil, nil)
        let acceptedConn = Connection(acceptedFD)
        let readPID = acceptedFD >= 0 ? acceptedConn.peerPID() : nil
        Darwin.close(clientFD)
        if acceptedFD >= 0 { acceptedConn.close() }
        check("the kernel says which process is at the other end of a unix socket",
              readPID == getpid(), "read=\(String(describing: readPID))")

        // The callers are separate processes that can only talk to the socket. Not
        // `cua --call`: turned away, that would go and do the work itself, through the
        // real service.
        let netcat = "/usr/bin/nc"
        guard FileManager.default.isExecutableFile(atPath: netcat) else {
            Terminal.out("SKIP the daemon and its callers' hosts: no \(netcat) to be the other process")
            return
        }
        try? JSON.dumps(["mode": "open", "screenshots": "off", "audit": ["enabled": false]])
            .write(toFile: Config.policyPath(), atomically: true, encoding: .utf8)
        guard let service = try? Service(log: nil, oneShot: true, hosts: []) else {
            check("a service for the daemon is made", false)
            return
        }
        service.caller = .nobody
        let tableLock = NSLock()
        var acted = 0
        service.transport = { type, payload, _ in
            guard type == Authorization.policyRequest else {
                tableLock.lock()
                acted += 1
                tableLock.unlock()
                return ["ok": true, "result": NSNull()]
            }
            let named = (payload["app"] as? String) ?? ""
            let known: [String: (String, String)] = [
                "DaemonOwn": ("com.example.daemonown", "/Apps/DaemonOwn.app"),
                "ClientOne": ("com.example.clientone", "/Apps/ClientOne.app"),
                "ClientTwo": ("com.example.clienttwo", "/Apps/ClientTwo.app"),
            ]
            let info = known[named] ?? ("com.apple.TextEdit", "/System/Applications/TextEdit.app")
            return ["ok": true, "result": [
                "decision": "allowed",
                "target": ["bundleIdentifier": info.0, "displayName": named, "appPath": info.1],
            ] as [String: Any]]
        }

        let daemonPID = getpid()
        var bundleOf: [Int32: String] = [:]
        var looked: [Int32] = []
        Hosts.lookup = { pid in
            tableLock.lock()
            defer { tableLock.unlock() }
            looked.append(pid)
            if pid == daemonPID { return (1, "/Apps/DaemonOwn.app/Contents/MacOS/DaemonOwn") }
            return bundleOf[pid].map { (1, "/Apps/\($0).app/Contents/MacOS/\($0)") }
        }
        Hosts.identifier = { path in
            ["/Apps/DaemonOwn.app": "com.example.daemonown", "/Apps/ClientOne.app": "com.example.clientone",
             "/Apps/ClientTwo.app": "com.example.clienttwo"][path]
        }

        let resident = Daemon.Resident(handle: CommandLineTool.daemonHandler(for: service), log: { _ in })
        let exited = DispatchSemaphore(value: 0)
        Thread.detachNewThread {
            _ = resident.run()
            exited.signal()
        }
        let deadline = Date().addingTimeInterval(3)
        while Daemon.ping() == nil, Date() < deadline { usleep(20_000) }
        guard Daemon.ping() != nil else {
            check("a daemon listens for the host checks", false)
            resident.leave()
            _ = exited.wait(timeout: .now() + 3)
            return
        }

        /// One request from a process of its own, which is hosted by `bundle` (or
        /// cannot be looked up at all): what the daemon answered, line by line.
        func ask(hostedBy bundle: String?, about app: String) -> (pid: Int32, replies: [[String: Any]]) {
            let input = Pipe(), output = Pipe()
            let child = Process()
            child.executableURL = URL(fileURLWithPath: netcat)
            child.arguments = ["-U", Daemon.socketPath()]
            child.standardInput = input
            child.standardOutput = output
            child.standardError = FileHandle.nullDevice
            guard (try? child.run()) != nil else { return (-1, []) }
            let pid = child.processIdentifier
            tableLock.lock()
            bundleOf[pid] = bundle
            tableLock.unlock()
            let watchdog = DispatchWorkItem { child.terminate() }
            DispatchQueue.global().asyncAfter(deadline: .now() + 15, execute: watchdog)
            let request: [String: Any] = ["tool": "click", "arguments": ["app": app, "element_index": 1],
                                          "build": Daemon.build(), "settings": Daemon.settings()]
            try? input.fileHandleForWriting.write(contentsOf: Data((JSON.dumps(request) + "\n").utf8))
            // The daemon hangs up after its answer, and that is when the other side ends.
            let data = output.fileHandleForReading.readDataToEndOfFile()
            try? input.fileHandleForWriting.close()
            child.waitUntilExit()
            watchdog.cancel()
            let lines = String(decoding: data, as: UTF8.self).split(separator: "\n")
            return (pid, lines.compactMap { JSON.object(String($0)) })
        }
        func outcome(_ replies: [[String: Any]]) -> String {
            guard replies.count == 2, JSON.truthy(replies[0]["accepted"]),
                  let payload = replies[1]["payload"] as? [String: Any] else {
                return "refused: " + ((replies.first?["refused"] as? String) ?? "?")
            }
            let text = ((payload["content"] as? [[String: Any]])?.first?["text"] as? String) ?? ""
            return JSON.truthy(payload["isError"]) ? text : "done"
        }
        func hosting(_ name: String) -> String {
            "\(name) hosts the agent that is asking, so Computer Use never drives it. No policy or approval changes that."
        }

        let oneSelf = ask(hostedBy: "ClientOne", about: "ClientOne")
        let oneDaemon = ask(hostedBy: "ClientOne", about: "DaemonOwn")
        let twoOther = ask(hostedBy: "ClientTwo", about: "ClientOne")
        let twoSelf = ask(hostedBy: "ClientTwo", about: "ClientTwo")
        tableLock.lock()
        let lookedUp = looked, actedSoFar = acted
        tableLock.unlock()
        let outcomes = [oneSelf, oneDaemon, twoOther, twoSelf].map { outcome($0.replies) }
        check("the daemon judges each request by the apps its sender runs in: not by its own, not by the sender before",
              outcomes == [hosting("ClientOne"), "done", "done", hosting("ClientTwo")]
                && lookedUp == [oneSelf.pid, oneDaemon.pid, twoOther.pid, twoSelf.pid]
                && !lookedUp.contains(daemonPID) && actedSoFar == 2,
              "\(outcomes) looked=\(lookedUp) acted=\(actedSoFar)")
        // Between two requests the daemon serves nobody, and a call that reached its
        // service some other way would drive nothing.
        let between = service.handleToolCall("click", ["app": "TextEdit", "element_index": 1])
        tableLock.lock()
        let actedBetween = acted
        tableLock.unlock()
        check("between two requests the daemon's service has no caller, and drives nothing",
              service.hosts == nil && JSON.truthy(between["isError"])
                && ((between["content"] as? [[String: Any]])?.first?["text"] as? String) == untraceable
                && actedBetween == actedSoFar,
              JSON.dumps(between))

        // A sender whose chain cannot be followed (it may be gone already) is not
        // served: the daemon does not answer for somebody it cannot place.
        let unplaced = ask(hostedBy: nil, about: "TextEdit")
        Connection.peerPIDReader = { _ in nil }
        let unnamed = ask(hostedBy: "ClientOne", about: "TextEdit")
        let fellBack = try? Daemon.call(["tool": "click", "arguments": ["app": "TextEdit"]])
        Connection.peerPIDReader = kept.2
        tableLock.lock()
        let actedAfter = acted
        tableLock.unlock()
        let stillThere = Daemon.ping()?["pid"] as? Int == Int(daemonPID)
        _ = Daemon.stop()
        _ = exited.wait(timeout: .now() + 3)
        check("a sender the daemon cannot place, or cannot name, is turned away to do the work itself, and nothing is done for it",
              outcome(unplaced.replies) == "refused: peer" && outcome(unnamed.replies) == "refused: peer"
                && fellBack == nil && actedAfter == actedSoFar && stillThere,
              "\(outcome(unplaced.replies)) | \(outcome(unnamed.replies)) fellBack=\(JSON.dumps(fellBack)) "
                + "acted=\(actedAfter) alive=\(stillThere)")
    }

    // MARK: --debug-dump host-decide

    private static func hostDecideDump(_ scratch: String) {
        let stateAbsent = scratch + "/dump-creates-nothing"
        var env = Config.environment
        env["CUA_MCP_STATE_DIR"] = stateAbsent
        env["CUA_MCP_POLICY"] = stateAbsent + "/policy.json"

        func dump(_ input: String) -> (status: Int32, out: String) {
            let inPipe = Pipe(), outPipe = Pipe()
            let proc = Process()
            proc.executableURL = URL(fileURLWithPath: Config.entry)
            proc.arguments = ["--debug-dump", "host-decide"]
            proc.environment = env
            proc.standardInput = inPipe
            proc.standardOutput = outPipe
            proc.standardError = FileHandle.nullDevice
            guard (try? proc.run()) != nil else { return (-1, "") }
            try? inPipe.fileHandleForWriting.write(contentsOf: Data(input.utf8))
            try? inPipe.fileHandleForWriting.close()
            let data = outPipe.fileHandleForReading.readDataToEndOfFile()
            proc.waitUntilExit()
            return (proc.terminationStatus, String(decoding: data, as: UTF8.self))
        }

        let ordinary = dump("""
            {"start": 100,
             "processes": [{"pid": 100, "parent": 90, "path": "/Users/u/Applications/CUA Console.app/Contents/MacOS/cua"},
                           {"pid": 90, "parent": 1, "path": null}],
             "identifiers": {"/Users/u/Applications/CUA Console.app": "com.codex-computer-use.console"},
             "target": {"bundleID": "com.example.app", "displayName": "Example", "appPath": "/Applications/Example.app"},
             "app": "Example"}
            """)
        let hosting = dump("""
            {"start": 10,
             "processes": [{"pid": 10, "parent": 1, "path": "/Applications/Zed.app/Contents/MacOS/zed"}],
             "identifiers": {"/Applications/Zed.app": "dev.zed.Zed"},
             "target": {"bundleID": "dev.zed.Zed", "displayName": "Zed", "appPath": "/Applications/Zed.app"},
             "app": "Zed"}
            """)
        let known = dump("""
            {"start": 10,
             "processes": [{"pid": 10, "parent": 1, "path": "/usr/bin/env"}],
             "identifiers": {},
             "target": {"bundleID": "org.alacritty", "displayName": "Alacritty", "appPath": "/Applications/Alacritty.app"},
             "app": "Alacritty"}
            """)
        let hostsOnly = dump("""
            {"start": 10,
             "processes": [{"pid": 10, "parent": 1, "path": "/Applications/Zed.app/Contents/MacOS/zed"}],
             "identifiers": {"/Applications/Zed.app": "dev.zed.Zed"}}
            """)
        // The parent is not in the table: the chain cannot be followed, and nothing is driven.
        let unknown = dump("""
            {"start": 10,
             "processes": [{"pid": 10, "parent": 20, "path": "/usr/bin/env"}],
             "target": {"bundleID": "com.apple.TextEdit", "displayName": "TextEdit", "appPath": "/System/Applications/TextEdit.app"},
             "app": "TextEdit"}
            """)
        let said = [ordinary, hosting, known, hostsOnly, unknown].map { JSON.object($0.out) ?? [:] }
        check("--debug-dump host-decide answers from its input alone: the hosts, and why a target is refused if it is",
              [ordinary, hosting, known, hostsOnly, unknown].allSatisfy { $0.status == 0 }
                && JSON.dumps(said[0]["hosts"])
                    == #"[{"bundleID": "com.codex-computer-use.console", "name": "CUA Console", "path": "/Users/u/Applications/CUA Console.app"}]"#
                && said[0]["refused"] is NSNull
                && JSON.dumps(said[1]["refused"])
                    == #"{"hosting": true, "message": "Zed hosts the agent that is asking, so Computer Use never drives it. No policy or approval changes that.", "name": "Zed"}"#
                && JSON.dumps(said[2]["refused"])
                    == #"{"hosting": false, "message": "Alacritty is an app agents run in, so Computer Use never drives it. No policy or approval changes that.", "name": "Alacritty"}"#
                && Set(said[3].keys) == ["hosts"]
                && said[4]["hosts"] is NSNull && (said[4]["refused"] as? [String: Any])?["message"] as? String == untraceable
                && !FileManager.default.fileExists(atPath: stateAbsent),
              [ordinary, hosting, known, hostsOnly, unknown].map(\.out).joined(separator: " | "))

        let malformed = [
            "", "{not json", "[]", "{}",
            #"{"start": "10", "processes": []}"#,
            #"{"start": true, "processes": []}"#,
            #"{"start": 1.5, "processes": []}"#,
            #"{"start": 10}"#,
            #"{"start": 10, "processes": "bad"}"#,
            #"{"start": 10, "processes": [1]}"#,
            #"{"start": 10, "processes": [{"pid": 10}]}"#,
            #"{"start": 10, "processes": [{"pid": 10, "parent": 1, "path": 5}]}"#,
            #"{"start": 10, "processes": [], "identifiers": []}"#,
            #"{"start": 10, "processes": [], "identifiers": {"/a.app": 5}}"#,
            #"{"start": 10, "processes": [], "target": "bad"}"#,
            #"{"start": 10, "processes": [], "app": "Example"}"#,
            #"{"start": 10, "processes": [], "target": {"bundleID": 1}, "app": "x"}"#,
            #"{"start": 10, "processes": [], "target": {"bundleID": "x"}, "app": 1}"#,
        ]
        let statuses = malformed.map { dump($0).status }
        check("--debug-dump host-decide exits 2 on input it cannot read",
              statuses.allSatisfy { $0 == 2 } && !FileManager.default.fileExists(atPath: stateAbsent),
              "\(statuses)")
    }
}
