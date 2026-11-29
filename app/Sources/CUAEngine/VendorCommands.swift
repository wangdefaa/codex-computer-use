import Foundation

/// The runtime's commands as the command line and the management app reach them:
/// copying one from this Mac, bringing the previous one back, saying what is there.
extension Config {
    /// The runtime tree unless it is `excluded`: where a copy into that one could come from.
    static func vendorDir(excluding excluded: String?) -> String? {
        let skip = Vendor.given(excluded).map(Vendor.destination)
        let path = vendorHomeTree
        return path != skip && Vendor.isCompleteTree(path) ? path : nil
    }

    /// The service bundle as shipped by Codex, or nil.
    static func installedServiceApp() -> String? {
        let shipped = [
            Vendor.join(codexHome, "computer-use", vendorServiceSubpath),
            Vendor.join(home, "Library", "Application Support", "Codex", "computer-use", vendorServiceSubpath),
        ]
        return shipped.first(where: isDirectory) ?? bundledComponent(Vendor.serviceInCuaNode)
    }

    /// `<Codex app>/Contents/Resources/cua_node/<relative>`, from the first app that has it.
    static func bundledComponent(_ relative: String) -> String? {
        codexAppCandidates().map { Vendor.join($0, Vendor.cuaRel, relative) }
            .first { FileManager.default.fileExists(atPath: $0) }
    }
}

extension Guard {
    /// How the user should call this program, for use inside hints.
    static func fetchEntry() -> String { shellQuoted(Config.entry) }

    /// Shown when this library runs inside a host with no CLI stand-in (CUA Console).
    static let consoleRuntimeHint =
        "No runtime is installed; install or copy one from the Runtime page of CUA Console."

    /// The remedy to show when no runtime is installed: the exact commands, not a
    /// pointer to the README, or the Runtime page when running without a stand-in.
    static func fetchVendorHint() -> String {
        guard shimEntry() != nil else { return consoleRuntimeHint }
        let entry = fetchEntry()
        return "No runtime is installed.\n"
            + "  Download one from OpenAI's distribution feed:\n"
            + "    \(entry) --fetch-vendor\n"
            + "  or copy it from an installed Codex app:\n"
            + "    \(entry) --install-vendor"
    }

    /// What a check of the prerequisites says when the signed `node_repl` is missing.
    static func runtimeMissing() -> String {
        guard shimEntry() != nil else { return consoleRuntimeHint }
        return "codex-computer-use: the runtime (the signed `node_repl`) is not installed.\n"
            + "  Download it:               \(fetchEntry()) --fetch-vendor\n"
            + "  or copy it from Codex.app: \(fetchEntry()) --install-vendor"
    }

    /// Message when copying from an existing runtime or Codex app cannot find all pieces.
    static func noInstallSourceMessage(_ missing: [String]) -> String {
        if shimEntry() == nil {
            return "No usable runtime to copy from (missing: \(missing.joined(separator: ", "))); "
                + "install the Codex desktop app or download one from the Runtime page of CUA Console."
        }
        return "no usable runtime to copy from (missing: \(missing.joined(separator: ", "))).\n"
            + "  Install the Codex desktop app, or download one: \(fetchEntry()) --fetch-vendor"
    }

    /// Copy the runtime into `destination` (default ~/.codex-computer-use/vendor/macos).
    ///
    /// The source is another vendor tree when one exists, else the installed Codex
    /// app. Copying and verification are `Vendor`'s, so `--install-vendor` and
    /// `--fetch-vendor` check the same signatures and team identifier. The copy is
    /// staged and verified before touching `destination` or `<destination>.previous`.
    static func installVendor(_ destination: String? = nil, _ log: Log? = nil, force: Bool = false) -> (Bool, String) {
        let log = log ?? { _ in }
        let destination = Vendor.destination(Vendor.given(destination) ?? Config.vendorHomeTree)
        do {
            try Vendor.recoverInterrupted(destination, log)
        } catch {
            return (false, "install failed: \(message(of: error))")
        }
        let targetApp = Vendor.join(destination, Config.vendorServiceSubpath)
        if Config.isDirectory(targetApp), !force {
            return (false, "\(targetApp) already exists; pass --force to replace it")
        }
        let (origin, service, bin) = installSource(destination)
        let missing = missingPieces(service, bin)
        guard missing.isEmpty, let service, let bin else {
            return (false, noInstallSourceMessage(missing))
        }
        log("installing from \(origin)")
        var staging: String?
        defer { if let staging { Vendor.removeTree(staging) } }
        do {
            let staged = try Vendor.stageTree(service: service, bin: bin, destination, log)
            staging = staged
            let report = Vendor.verifyTree(staged, log)
            guard report.ok else {
                return (false, "staged copy for \(destination) failed verification: \(report.errors.joined(separator: "; "))")
            }
            try Vendor.commitTree(staged, to: destination, log)
            staging = nil
        } catch {
            return (false, "install failed: \(message(of: error))")
        }
        return (true, "\(destination) (signatures valid, team \(Vendor.expectedTeamID))")
    }

    /// Bring back the runtime the last replacement set aside (and set this one aside).
    static func restoreVendor(_ destination: String? = nil, _ log: Log? = nil) -> (Bool, String) {
        let log = log ?? { _ in }
        let destination = Vendor.destination(Vendor.given(destination) ?? Config.vendorHomeTree)
        do {
            try Vendor.recoverInterrupted(destination, log)
        } catch {
            return (false, "restore failed: \(message(of: error))")
        }
        let previous = Vendor.previousTree(destination)
        guard Vendor.isCompleteTree(previous) else {
            return (false, "no previous runtime is kept at \(previous)")
        }
        do {
            let report = Vendor.verifyTree(previous, log)
            guard report.ok else {
                return (false, "previous runtime at \(previous) failed verification: \(report.errors.joined(separator: "; "))")
            }
            guard try Vendor.restorePrevious(destination, log) else {
                return (false, "no previous runtime is kept at \(previous)")
            }
        } catch {
            return (false, "restore failed: \(message(of: error))")
        }
        return (true, "\(destination) (signatures valid, team \(Vendor.expectedTeamID))")
    }

    private static func message(of error: Error) -> String {
        (error as? EngineError)?.message ?? error.localizedDescription
    }

    /// After the runtime on disk changed: stop what still runs the one it replaced.
    /// The next call starts the new service through launchd. A service that the
    /// Codex desktop app owns is left alone.
    @discardableResult
    static func retireRunning(_ log: Log? = nil) -> Bool {
        if codexAppRunning() {
            log?("the Codex desktop app is running; its Computer Use service is left as it is")
            return false
        }
        return stopService(log)
    }

    /// Where `installVendor(destination)` would copy from, or nil when from nowhere.
    static func installOrigin(_ destination: String) -> String? {
        let (origin, service, bin) = installSource(Vendor.destination(destination))
        return missingPieces(service, bin).isEmpty ? origin : nil
    }

    /// (origin, service bundle, bin folder) to copy from; the last two may be missing.
    static func installSource(_ destination: String) -> (origin: String, service: String?, bin: String?) {
        if let tree = Config.vendorDir(excluding: destination) {
            return (tree, Vendor.join(tree, Config.vendorServiceSubpath), Vendor.join(tree, "bin"))
        }
        let nodeRepl = Config.bundledComponent(Vendor.join("bin", "node_repl"))
        return ("the installed Codex app", Config.installedServiceApp(), nodeRepl.map(Vendor.dirname))
    }

    static func missingPieces(_ service: String?, _ bin: String?) -> [String] {
        var missing = Vendor.given(service).map(Config.isDirectory) == true ? [] : ["service bundle"]
        for name in ["node_repl", "node"] where Vendor.given(bin).map({ Config.isFile(Vendor.join($0, name)) }) != true {
            missing.append(name)
        }
        return missing
    }
}

extension Vendor {
    /// Stops what still runs a runtime that was replaced: the resident process, then
    /// the service. A variable so that a test can see that it would have been
    /// called: no test may stop the service the user is running.
    static var retire: (Log?) -> Void = { log in
        _ = Daemon.stop()
        Guard.retireRunning(log)
    }

    /// When `tree` is the runtime in use, nothing may keep running what it replaced.
    static func runtimeReplaced(_ tree: String, _ log: Log? = nil) {
        guard let inUse = Config.vendorDir(), realpath(inUse) == realpath(Config.expandUser(tree)) else { return }
        retire(log)
    }

    /// `--fetch-vendor [VERSION]`: "verified" for the newest build the project has
    /// tested, "latest", or a version or build number. Downloads, checks the archive
    /// and code signatures, swaps the runtime in and retires whatever still ran the
    /// old one. Returns (true, the JSON report) or (false, why it stopped).
    public static func fetch(_ wanted: String = "verified", force: Bool = false, dryRun: Bool = false,
                             _ log: Log? = nil) -> (ok: Bool, detail: String) {
        fetch(wanted, force: force, dryRun: dryRun, log: log, retireLog: log)
    }

    static func fetch(_ wanted: String = "verified", force: Bool = false, dryRun: Bool = false,
                      log: Log? = nil, retireLog: Log? = nil) -> (ok: Bool, detail: String) {
        var argv: [String] = []
        if wanted == "latest" {
            argv.append("--latest")
        } else if wanted != "verified" {
            argv += ["--version", wanted]
        }
        if force { argv.append("--force") }
        if dryRun { argv.append("--dry-run") }
        let report = log ?? { _ in }
        do {
            let out = try main(argv, defaultDest: Config.vendorHomeTree, report)
            if !dryRun { runtimeReplaced(Config.vendorHomeTree, retireLog ?? report) }
            return (true, out)
        } catch let error as EngineError {
            return (false, error.message)
        } catch {
            return (false, "codex-computer-use: \(error.localizedDescription)")
        }
    }

    /// `--install-vendor [DIR]`: copy from another tree or the Codex app on this Mac,
    /// check signatures and team id, swap in and retire what ran the old one.
    public static func install(_ destination: String? = nil, force: Bool = false,
                               _ log: Log? = nil) -> (ok: Bool, detail: String) {
        let tree = given(destination) ?? Config.vendorHomeTree
        let (ok, detail) = Guard.installVendor(tree, log, force: force)
        if ok { runtimeReplaced(tree, log) }
        return (ok, detail)
    }

    /// `--restore-vendor [DIR]`: swap back to the runtime set aside by the last
    /// replacement, check its signatures and retire what ran the old one.
    public static func restore(_ destination: String? = nil, _ log: Log? = nil) -> (ok: Bool, detail: String) {
        let tree = given(destination) ?? Config.vendorHomeTree
        let (ok, detail) = Guard.restoreVendor(tree, log)
        if ok { runtimeReplaced(tree, log) }
        return (ok, detail)
    }

    // MARK: what the management app shows

    /// `--manage vendor`: the runtime in use, where it came from, and what it could
    /// be replaced from.
    static func manageReport() -> [String: Any] {
        let tree = Config.vendorDir()
        let service = Config.cuaServiceApp()
        let info = Config.bundleInfo(service)
        // What System Settings lists it as, for the two permissions.
        let name = JSON.truthy(info["CFBundleDisplayName"]) ? info["CFBundleDisplayName"] : info["CFBundleName"]
        return [
            "inUse": tree ?? NSNull(),
            "home": Config.vendorHomeTree,
            "service": ["path": Config.isDirectory(service) ? service : NSNull(), "name": name ?? NSNull(),
                        "version": info["CFBundleShortVersionString"] ?? NSNull(),
                        "build": info["CFBundleVersion"] ?? NSNull()] as [String: Any],
            "provenance": provenance(of: tree) ?? NSNull(),
            "previous": previousRuntime() ?? NSNull(),
            "verified": verifiedVersions.map(\.version),
            "candidates": Config.vendorReport(),
            "copySource": Guard.installOrigin(Config.vendorHomeTree) ?? NSNull(),
            "arch": feedArch(),
            "feed": feedURL,
        ]
    }

    /// The runtime `--restore-vendor` would bring back, or nil.
    static func previousRuntime() -> [String: Any]? {
        let kept = previousTree(Config.vendorHomeTree)
        guard isCompleteTree(kept) else { return nil }
        let info = Config.bundleInfo(join(kept, Config.vendorServiceSubpath))
        return ["path": kept, "version": info["CFBundleShortVersionString"] ?? NSNull(),
                "build": info["CFBundleVersion"] ?? NSNull(), "provenance": provenance(of: kept) ?? NSNull()]
    }

    /// What `--fetch-vendor` wrote next to a runtime it installed; nil for any other.
    ///
    /// `verified` is judged against today's list, not the mark written at download
    /// time: a build is downloaded and exercised first and joins the list afterwards.
    static func provenance(of tree: String?) -> [String: Any]? {
        guard let data = Files.read(join(tree ?? "", "provenance.json")),
              let record = JSON.parse(data) as? [String: Any] else { return nil }
        // A section that is there must be an object; one that is missing or empty is none.
        func section(_ key: String) -> [String: Any]? {
            JSON.truthy(record[key]) ? record[key] as? [String: Any] : [:]
        }
        guard let feed = section("feed"), let origin = section("origin"), let signature = section("signature")
        else { return nil }
        return [
            "version": feed["version"] ?? NSNull(),
            "released": feed["release_date"] ?? NSNull(),
            "verified": (feed["version"] as? String).map { version in verifiedVersions.contains { $0.version == version } } ?? false,
            "fetchedAt": record["fetched_at"] ?? NSNull(),
            "origin": origin["kind"] ?? NSNull(),
            "signatureChecked": JSON.truthy(signature["checked"]),
        ]
    }

    /// `--manage vendor-feed`: the builds OpenAI's feed offers this Mac. Reads the
    /// feed; downloads nothing. Throws `.runtime` with the reason when it cannot.
    static func manageFeed() throws -> [String: Any] {
        let releases: [Release]
        do {
            releases = try parseAppcast(try fetchBytes(feedURL, 30))
        } catch {
            throw EngineError.runtime("could not read \(feedURL): \((error as? EngineError)?.message ?? error.localizedDescription)")
        }
        let arch = feedArch()
        let verified = Set(verifiedVersions.map(\.version))
        let listed: [[String: Any]] = releases.filter { archMatches($0, arch) }.map { release in
            ["version": release.version, "build": release.build,
             "published": epoch(release.date).map { $0 as Any } ?? NSNull(), "bytes": release.length,
             "minimumSystem": release.minimumSystem, "verified": verified.contains(release.version),
             "signed": !release.edSignature.isEmpty]
        }
        return ["feed": feedURL, "arch": arch, "releases": listed]
    }
}

extension CommandLineTool {
    /// The flags that are about the runtime.
    static let runtimeFlags = ["--vendor", "--vendor-list", "--fetch-vendor", "--install-vendor", "--restore-vendor",
                               "--dry-run", "--force"]

    /// Whether an argument after a flag that may stand alone is that flag's value,
    /// by the rules Python's argparse goes by: anything but another flag.
    static func isValue(_ argument: String) -> Bool {
        if !argument.hasPrefix("-") || argument == "-" || argument.contains(" ") { return true }
        // A negative number is a value too.
        let digits = argument.dropFirst().split(separator: ".", maxSplits: 1, omittingEmptySubsequences: false)
        let numeric = digits.allSatisfy { $0.utf8.allSatisfy { $0 >= 48 && $0 <= 57 } }
        return numeric && !(digits.last ?? "").isEmpty
    }

    /// Take one of the runtime's flags from the command line. nil, or what is wrong.
    static func takeRuntimeFlag(_ flag: String, _ attached: String?, _ rest: inout ArraySlice<String>,
                                into options: inout Options) -> String? {
        func given() -> String? {
            if let attached { return attached }
            guard let next = rest.first, isValue(next) else { return nil }
            rest.removeFirst()
            return next
        }
        switch flag {
        case "--fetch-vendor": options.fetchVendor = given() ?? "verified"
        case "--install-vendor": options.installVendor = given() ?? Config.vendorHomeTree
        case "--restore-vendor": options.restoreVendor = given() ?? Config.vendorHomeTree
        default:
            if attached != nil { return "\(flag) takes no value" }
            options.flags.insert(flag)
        }
        return nil
    }

    /// The runtime's commands, in the order the Python engine tries them: the first
    /// one that is set wins. nil when none of them was asked for.
    static func runtimeCommand(_ options: Options) throws -> Int32? {
        let has = options.flags.contains
        let progress: Vendor.Log = { Terminal.err("[fetch-vendor] " + $0) }
        if has("--vendor") {
            Terminal.out(vendorTable())
            return 0
        }
        if has("--vendor-list") {
            Terminal.out(try Vendor.main(["--list"], defaultDest: Config.vendorHomeTree, progress))
            return 0
        }
        if let wanted = Vendor.given(options.fetchVendor) {
            let (ok, detail) = Vendor.fetch(wanted, force: has("--force"), dryRun: has("--dry-run"),
                                            log: progress, retireLog: Terminal.log)
            if ok { Terminal.out(detail) } else { Terminal.err(detail) }
            return ok ? 0 : 1
        }
        if let tree = Vendor.given(options.installVendor) {
            let (ok, detail) = Vendor.install(tree, force: has("--force"), Terminal.log)
            Terminal.out(detail)
            return ok ? 0 : 1
        }
        if let tree = Vendor.given(options.restoreVendor) {
            let (ok, detail) = Vendor.restore(tree, Terminal.log)
            Terminal.out(detail)
            return ok ? 0 : 1
        }
        return nil
    }

    /// What `--vendor` prints: where the runtime is looked for and what is there.
    static func vendorTable() -> String {
        let resolved = Config.vendorDir()
        func row(_ use: String, _ service: String, _ nodeRepl: String, _ node: String, _ path: String) -> String {
            [Vendor.padded(use, 6), Vendor.padded(service, 8), Vendor.padded(nodeRepl, 10), Vendor.padded(node, 6), path]
                .joined(separator: " ")
        }
        func yesNo(_ flag: Any?) -> String { JSON.truthy(flag) ? "yes" : "no" }
        var lines = ["resolved: \(resolved ?? "(none)")", "", row("use", "service", "node_repl", "node", "path")]
        for entry in Config.vendorReport() {
            let path = (entry["path"] as? String) ?? ""
            lines.append(row(path == resolved ? "<-" : "", yesNo(entry["service"]), yesNo(entry["node_repl"]),
                             yesNo(entry["node"]), path))
        }
        if resolved == nil { lines += ["", Guard.fetchVendorHint()] }
        return lines.joined(separator: "\n")
    }
}

/// What a test holds against the Python engine's runtime code: `--debug-dump vendor-…`.
///
/// None of them reads the real feed, stops the service or downloads from a host
/// that is not this machine, and the ones that write do so only under the
/// temporary folder. The archive's signature is checked against the pinned key as
/// everywhere else: no dump installs anything that check would refuse.
enum VendorDump {
    static func run(_ name: String) throws -> Int32? {
        guard name.hasPrefix("vendor-") else { return nil }
        var said: [String] = [], retired = false
        let log: Vendor.Log = { said.append($0) }
        Vendor.retire = { _ in retired = true }
        Vendor.fetchBytes = { _, _ in throw EngineError.runtime("no feed is read from here") }

        /// What a step gave, or the words it stopped with, and the lines it logged.
        func outcome(_ step: () throws -> [String: Any]) -> [String: Any] {
            var result: [String: Any]
            do {
                result = try step()
            } catch {
                result = ["died": (error as? EngineError)?.message ?? error.localizedDescription]
            }
            result["log"] = said
            return result
        }
        let input = FileHandle.standardInput.readDataToEndOfFile()
        let asked = JSON.parse(input) as? [String: Any] ?? [:]
        func text(_ key: String) -> String { (asked[key] as? String) ?? "" }
        let release = Vendor.Release(asked["release"] as? [String: Any] ?? [:])
        let result: Any

        switch name {
        case "vendor-constants":
            result = [
                "feed": Vendor.feedURL, "pubkey": Vendor.sparklePublicKey, "team": Vendor.expectedTeamID,
                "appName": Vendor.feedAppName, "bundleID": Vendor.expectedBundleID,
                "serviceIdentifier": Vendor.serviceIdentifier, "serviceName": Vendor.serviceName,
                "cuaRel": Vendor.cuaRel, "serviceRel": Vendor.serviceRel, "namespace": Vendor.sparkleNamespace,
                "userAgent": Vendor.userAgent, "chunk": Vendor.chunk, "previousSuffix": Vendor.previousSuffix,
                "stagingSuffix": Vendor.stagingSuffix, "codesign": Vendor.codesign,
                "unzip": Vendor.unzip, "ditto": Vendor.ditto,
                "verified": Vendor.verifiedVersions.map { ["version": $0.version, "build": $0.build, "note": $0.note] },
                "verifiedNewestFirst": Vendor.verifiedNewestFirst(),
                "arch": Vendor.feedArch(), "machine": Vendor.machine(), "tempDir": Vendor.tempDir(),
                "archiveDir": Vendor.targetDirForArchive(), "home": Config.vendorHomeTree,
                "entry": Guard.fetchEntry(), "hint": Guard.fetchVendorHint(), "missing": Guard.runtimeMissing(),
                "startHint": Guard.noRuntimeHint(),
            ] as [String: Any]
        case "vendor-paths":
            // ["path", …]: what Python's os.path makes of each.
            result = (JSON.parse(input) as? [String] ?? []).map { path -> [String: Any] in
                ["normpath": Vendor.normpath(path), "abspath": Vendor.abspath(path), "realpath": Vendor.realpath(path),
                 "previous": Vendor.previousTree(path), "basename": Vendor.basename(path),
                 "dirname": Vendor.dirname(path), "repr": Vendor.repr(path), "int": Vendor.int(path) ?? NSNull()]
            }
        case "vendor-dates":
            result = (JSON.parse(input) as? [String] ?? []).map { Vendor.epoch($0).map { $0 as Any } ?? NSNull() }
        case "vendor-base64":
            result = (JSON.parse(input) as? [String] ?? []).map { text -> Any in
                Vendor.base64(text).map { $0.map { String(format: "%02x", $0) }.joined() as Any } ?? NSNull()
            }
        case "vendor-appcast":
            // The feed itself on stdin.
            result = (try? Vendor.parseAppcast(input)).map { ["releases": $0.map(\.plain)] } ?? ["error": true]
        case "vendor-select":
            let releases = (asked["releases"] as? [[String: Any]] ?? []).map(Vendor.Release.init)
            var picked = outcome {
                ["release": try Vendor.selectRelease(releases, arch: text("arch"), version: asked["version"] as? String,
                                                     latest: JSON.truthy(asked["latest"])).plain]
            }
            picked["matches"] = releases.map { Vendor.archMatches($0, text("arch")) }
            result = picked
        case "vendor-feed":
            // {"argv", "appcast", "dest"}: `fetch-vendor` against a feed handed in.
            let argv = asked["argv"] as? [String] ?? []
            let appcast = Data(text("appcast").utf8)
            if let options = try? Vendor.Options(argv, defaultDest: asked["dest"] as? String),
               !options.list, !options.dryRun {
                // It goes on to download and to write: files of this machine, into scratch.
                try scratch(options.dest)
                try scratch(Vendor.given(options.archiveDir) ?? Vendor.targetDirForArchive())
                for listed in (try? Vendor.parseAppcast(appcast)) ?? [] { try local(listed.url) }
            }
            Vendor.fetchBytes = { _, _ in appcast }
            result = outcome { ["out": try Vendor.main(argv, defaultDest: asked["dest"] as? String, log)] }
        case "vendor-ed25519":
            let valid = Vendor.ed25519Valid(publicKey: Vendor.base64(text("key")) ?? Data(), signature: text("signature"),
                                            file: text("path"), log)
            result = ["valid": valid, "log": said] as [String: Any]
        case "vendor-authenticate":
            result = outcome { ["signature": try Vendor.authenticate(release, archive: text("archive"), log).report] }
        case "vendor-download":
            try local(text("url"))
            try scratch(text("destination"))
            result = outcome {
                ["size": try Vendor.download(text("url"), to: text("destination"),
                                             expectedLength: (asked["expected"] as? Int) ?? 0,
                                             resume: JSON.truthy(asked["resume"]), log)]
            }
        case "vendor-extract":
            try scratch(text("workdir"))
            result = outcome {
                let app = try Vendor.extractFromZip(text("archive"), text("workdir"), log)
                return ["app": app, "files": files(under: text("workdir"))]
            }
        case "vendor-source-app":
            result = outcome { ["app": try Vendor.checkSourceApp(text("app"), release, log)] }
        case "vendor-staged":
            // {"archive", "release"}: unpacked and checked in a folder of its own, which
            // is gone again when this returns. Nothing is installed.
            let workdir = try Vendor.makeWorkdir()
            var staged = outcome {
                let source = try Vendor.checkedSource(archive: text("archive"), workdir: workdir, release, log)
                return ["origin": source.origin, "app": source.info]
            }
            Vendor.removeTree(workdir)
            staged["workdir"] = Vendor.basename(workdir)
            result = staged
        case "vendor-verify":
            let report = asked["app"] != nil ? Vendor.verifyTreeFromApp(text("app"), log) : Vendor.verifyTree(text("tree"), log)
            result = ["ok": report.ok, "report": report.plain, "log": said] as [String: Any]
        case "vendor-provenance":
            var report = Vendor.Verification()
            report.components = asked["components"] as? [String: [String: Any]] ?? [:]
            Terminal.write(Vendor.provenanceText(Vendor.provenanceRecord(
                origin: asked["origin"] as? [String: Any] ?? [:], app: asked["app"] as? [String: Any] ?? [:],
                release: release, signature: asked["signature"] as? [String: Any] ?? [:], report: report)))
            return 0
        case "vendor-provenance-read":
            result = Vendor.provenance(of: asked["tree"] as? String) ?? NSNull()
        case "vendor-report":
            result = Vendor.manageReport()
        case "vendor-feed-report":
            let appcast = Data(text("appcast").utf8)
            Vendor.fetchBytes = { _, _ in appcast }
            do {
                result = try Vendor.manageFeed()
            } catch {
                result = ["error": (error as? EngineError)?.message ?? error.localizedDescription]
            }
        case "vendor-origin":
            let source = Guard.installSource(Vendor.destination(text("destination")))
            result = ["origin": Guard.installOrigin(text("destination")) ?? NSNull(),
                      "source": [source.origin, source.service ?? NSNull(), source.bin ?? NSNull()] as [Any],
                      "missing": Guard.missingPieces(source.service, source.bin)] as [String: Any]
        case "vendor-replaced":
            Vendor.runtimeReplaced(text("tree"), log)
            result = ["retired": retired]
        case "vendor-tree-op":
            let op = text("op"), dest = text("destination")
            if op == "complete" {
                result = ["complete": Vendor.isCompleteTree(dest)]
            } else {
                try scratch(dest)
                switch op {
                case "install":
                    result = outcome {
                        ["dest": try Vendor.installTree(service: text("service"), bin: text("bin"), dest, log)]
                    }
                case "set-aside":
                    result = outcome { ["previous": try Vendor.setAside(dest, log) ?? NSNull()] }
                case "restore":
                    result = outcome { ["restored": try Vendor.restorePrevious(dest, log)] }
                default:
                    throw EngineError.fatal("error: unknown tree op \(op)")
                }
            }
        default:
            return nil
        }
        Terminal.out(JSON.dumps(result, indent: 2))
        return 0
    }

    /// Refuse a path that is not under the temporary folder: a dump writes nowhere else.
    static func scratch(_ path: String) throws {
        let root = Vendor.realpath(Vendor.tempDir())
        guard Vendor.realpath(Vendor.destination(path)).hasPrefix(root + "/") else {
            throw EngineError.fatal("error: a dump writes only under the temporary folder (\(root)), not to \(path)")
        }
    }

    /// Refuse an address that is not a file or this machine: a dump reaches no other.
    static func local(_ url: String) throws {
        let parts = URLComponents(string: url)
        let here = parts?.scheme == "http" && ["127.0.0.1", "localhost"].contains(parts?.host ?? "")
        guard parts?.scheme == "file" || here else {
            throw EngineError.fatal("error: a dump downloads only from a file or from this machine, not from \(url)")
        }
    }

    /// Every file and link under a folder, by its path from there.
    static func files(under root: String) -> [String] {
        var found: [String] = []
        let walker = FileManager.default.enumerator(atPath: root)
        while let name = walker?.nextObject() as? String {
            if !Config.isDirectory(Vendor.join(root, name)) { found.append(name) }
        }
        return found.sorted(by: Vendor.scalarOrder)
    }
}
