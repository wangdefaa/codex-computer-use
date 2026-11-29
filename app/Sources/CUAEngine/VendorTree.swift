import Foundation

/// The runtime on disk: checking the code signatures of its pieces, taking them out
/// of an archive, and putting a tree in place while keeping the one it replaces.
extension Vendor {
    static let codesign = "/usr/bin/codesign"
    static let unzip = "/usr/bin/unzip"
    static let ditto = "/usr/bin/ditto"
    /// The Python engine waits for these tools for as long as they take. So does
    /// this, short of for ever: a bundle of a few hundred megabytes takes seconds.
    static let toolTimeout: TimeInterval = 3600

    /// Run one of the tools above and wait for it. One that cannot be started, or
    /// does not finish, has failed.
    private static func tool(_ arguments: [String]) -> Shell.Result {
        Shell.run(arguments, timeout: toolTimeout, keepError: true)
            ?? Shell.Result(status: -1, out: "", err: "\(basename(arguments[0])) could not be run")
    }

    private static func complaint(_ result: Shell.Result) -> String {
        result.err.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    // MARK: codesign

    /// (identifier, team identifier) as `codesign -dv` reports them, on stderr.
    static func codesignDetails(_ path: String) -> (identifier: String?, team: String?) {
        var identifier: String?, team: String?
        for line in complaint(tool([codesign, "-dv", "--verbose=2", path])).split(whereSeparator: \.isNewline) {
            func value() -> String {
                line[line.index(after: line.firstIndex(of: "=") ?? line.startIndex)...]
                    .trimmingCharacters(in: .whitespacesAndNewlines)
            }
            if line.hasPrefix("Identifier=") {
                identifier = value()
            } else if line.hasPrefix("TeamIdentifier=") {
                team = value()
            }
        }
        return (identifier, team)
    }

    /// What a check of the runtime's pieces found. It holds when there are no errors.
    struct Verification {
        /// label → {"identifier", "team"}, for provenance.json.
        var components: [String: [String: Any]] = [:]
        var errors: [String] = []
        var ok: Bool { errors.isEmpty }
        var plain: [String: Any] { ["components": components, "errors": errors] }
    }

    /// codesign-verify one component and check OpenAI's team identifier. nil, with
    /// the reason added to `errors`, unless both hold.
    static func verifyComponent(_ path: String, _ label: String, _ errors: inout [String], _ log: Log) -> [String: Any]? {
        guard FileManager.default.fileExists(atPath: path) else {
            errors.append("\(label): missing at \(path)")
            return nil
        }
        let checked = tool([codesign, "--verify", "--strict", path])
        guard checked.status == 0 else {
            let said = complaint(checked)
            errors.append("\(label): signature check failed: \(said.isEmpty ? "unknown" : said)")
            return nil
        }
        let (identifier, team) = codesignDetails(path)
        guard team == expectedTeamID else {
            errors.append("\(label): TeamIdentifier is \(repr(team)), expected \(repr(expectedTeamID))")
            return nil
        }
        log("  ok  \(padded(label, 26)) id=\(identifier ?? "None") team=\(expectedTeamID)")
        return ["identifier": identifier.map { $0 as Any } ?? NSNull(), "team": expectedTeamID]
    }

    /// Verify the service bundle, its executable and both binaries.
    static func verifyComponents(service: String, bin: String, _ log: Log) -> Verification {
        var report = Verification()
        let pieces = [
            (serviceName, service, serviceIdentifier),
            ("SkyComputerUseService", join(service, "Contents", "MacOS", "SkyComputerUseService"), serviceIdentifier),
            ("bin/node_repl", join(bin, "node_repl"), "node_repl"),
            ("bin/node", join(bin, "node"), "node"),
        ]
        for (label, path, expected) in pieces {
            guard let info = verifyComponent(path, label, &report.errors, log) else { continue }
            let identifier = info["identifier"] as? String
            if identifier != expected {
                report.errors.append("\(label): Identifier is \(repr(identifier)), expected \(repr(expected))")
            }
            report.components[label] = info
        }
        return report
    }

    /// Full verification of a vendor tree.
    static func verifyTree(_ tree: String, _ log: Log) -> Verification {
        var report = verifyComponents(service: join(tree, serviceName), bin: join(tree, "bin"), log)
        let nodeRepl = join(tree, "bin", "node_repl")
        if Config.isFile(nodeRepl), access(nodeRepl, X_OK) != 0 {
            report.errors.append("bin/node_repl is not executable")
        }
        return report
    }

    /// Verify the components inside a source app bundle before anything is copied.
    static func verifyTreeFromApp(_ app: String, _ log: Log) -> Verification {
        verifyComponents(service: join(app, serviceRel), bin: join(app, cuaRel, "bin"), log)
    }

    // MARK: taking the pieces out of an archive

    /// Pull only the runtime pieces out of the app archive: the outer Info.plist (to
    /// confirm the build), the two binaries, and every file of the sealed service
    /// bundle. The whole app is some 2 GB and none of the rest is needed.
    static func extractFromZip(_ archive: String, _ workdir: String, _ log: Log) throws -> String {
        let wanted = [
            "\(feedAppName)/Contents/Info.plist",
            "\(feedAppName)/\(cuaRel)/bin/node",
            "\(feedAppName)/\(cuaRel)/bin/node_repl",
            "\(feedAppName)/\(serviceRel)/*",
        ]
        log("extracting the runtime from \(basename(archive))")
        let result = tool([unzip, "-q", "-o", archive] + wanted + ["-d", workdir])
        guard result.status == 0 else {
            throw die("unzip failed (\(result.status)): \(complaint(result))\n  is \(archive) a Codex app archive?")
        }
        let root = join(workdir, feedAppName)
        guard Config.isDirectory(root) else {
            throw die("archive does not contain \(feedAppName); unexpected layout")
        }
        return root
    }

    // MARK: putting a tree in place

    /// The runtime a replacement pushed out is kept next to the new one, one
    /// generation deep: a build that turns out not to work can be undone.
    static let previousSuffix = ".previous"
    static let stagingSuffix = ".staging"

    /// A destination as it is spelled everywhere: absolute, with no slash at its end.
    static func tree(_ destination: String) -> String {
        var path = Vendor.destination(destination)
        while path.hasSuffix("/") { path.removeLast() }
        return path
    }

    static func previousTree(_ destination: String) -> String { tree(destination) + previousSuffix }
    static func stagingTree(_ destination: String) -> String { tree(destination) + stagingSuffix }

    /// True when `path` holds every piece of a runtime: service bundle, its binary,
    /// node_repl and node.
    static func isCompleteTree(_ path: String) -> Bool {
        let service = join(path, serviceName)
        return Config.isDirectory(service)
            && Config.isFile(join(service, "Contents", "MacOS", "SkyComputerUseService"))
            && Config.isFile(join(path, "bin", "node_repl"))
            && Config.isFile(join(path, "bin", "node"))
    }

    /// Put back a complete runtime left in `.swap` or `.previous.old` by an interrupted
    /// swap when its original place is empty; remove any other leftover.
    static func recoverInterrupted(_ destination: String, _ log: Log) throws {
        let destination = tree(destination)
        let previous = previousTree(destination)
        for (leftover, home) in [(destination + ".swap", destination),
                                 (destination + ".previous.old", previous)] {
            guard lexists(leftover) else { continue }
            if !lexists(home), isCompleteTree(leftover) {
                try move(leftover, home)
                log("recovered interrupted runtime to \(home)")
            } else {
                removeTree(leftover)
            }
        }
    }

    /// Move a complete runtime that is about to be replaced to `<destination>.previous`.
    /// Returns that path, or nil when `destination` does not hold a complete runtime.
    /// Processes started from the old tree keep running from it until they exit.
    static func setAside(_ destination: String, _ log: Log) throws -> String? {
        let destination = tree(destination)
        try recoverInterrupted(destination, log)
        guard isCompleteTree(destination) else { return nil }
        let previous = previousTree(destination)
        removeTree(previous)
        try move(destination, previous)
        log("kept the replaced runtime as \(previous)")
        return previous
    }

    /// Swap `destination` with the complete runtime set aside by the last replacement.
    /// When `destination` itself holds a complete runtime it becomes the kept one, so
    /// restoring twice is a round trip; an incomplete directory at `destination` is
    /// removed instead of landing in `<destination>.previous`. False when no complete
    /// runtime is kept.
    static func restorePrevious(_ destination: String, _ log: Log) throws -> Bool {
        let destination = tree(destination)
        try recoverInterrupted(destination, log)
        let previous = previousTree(destination)
        guard isCompleteTree(previous) else { return false }
        let parked = destination + ".swap"
        removeTree(parked)
        let hadDest = lexists(destination)
        let keepCurrent = isCompleteTree(destination)
        if hadDest { try move(destination, parked) }
        do {
            try move(previous, destination)
        } catch {
            if hadDest, lexists(parked), !lexists(destination) { try? move(parked, destination) }
            throw error
        }
        if keepCurrent {
            try move(parked, previous)
        } else if hadDest {
            removeTree(parked)
        }
        log("restored \(destination)")
        return true
    }

    /// Copy the three components into `<destination>.staging` beside `destination`.
    /// Nothing at `destination` or `<destination>.previous` is touched, so a failure
    /// at any step leaves the runtime in use alone and cleans up the partial staging
    /// folder.
    static func stageTree(service: String, bin: String, _ destination: String, _ log: Log) throws -> String {
        for name in ["node_repl", "node"] where !Config.isFile(join(bin, name)) {
            throw EngineError.runtime("missing \(name) in the source runtime")
        }
        let destination = tree(destination)
        let staging = stagingTree(destination)
        let parent = dirname(destination)
        if !parent.isEmpty { try makedirs(parent) }
        removeTree(staging)
        do {
            try copyComponents(service: service, bin: bin, staging, log)
        } catch {
            removeTree(staging)
            throw error
        }
        return staging
    }

    /// Put a complete staged tree into `destination`, keeping a complete replaced
    /// runtime as `<destination>.previous`.
    ///
    /// An existing `<destination>.previous` is replaced only once `staging` is safely
    /// in `destination`; an incomplete directory at `destination` is removed instead
    /// of moving into `<destination>.previous`.
    @discardableResult
    static func commitTree(_ staging: String, to destination: String, _ log: Log) throws -> String {
        let destination = tree(destination)
        try recoverInterrupted(destination, log)
        let previous = previousTree(destination)
        let parked = destination + ".swap"
        removeTree(parked)
        let hadDest = lexists(destination)
        let keepOld = isCompleteTree(destination)
        if hadDest { try move(destination, parked) }
        do {
            try move(staging, destination)
        } catch {
            if hadDest, lexists(parked), !lexists(destination) { try? move(parked, destination) }
            throw error
        }
        if keepOld {
            let oldPrevious = destination + ".previous.old"
            removeTree(oldPrevious)
            let hadPrev = lexists(previous)
            if hadPrev { try move(previous, oldPrevious) }
            do {
                try move(parked, previous)
            } catch {
                if hadPrev, lexists(oldPrevious), !lexists(previous) { try? move(oldPrevious, previous) }
                removeTree(parked)
                throw error
            }
            if hadPrev { removeTree(oldPrevious) }
            log("kept the replaced runtime as \(previous)")
        } else if hadDest {
            removeTree(parked)
        }
        return destination
    }

    /// Copy the three components into a vendor tree layout via a staging folder.
    ///
    /// `Codex Computer Use.app` is a sealed bundle, so it is copied with `/usr/bin/ditto`:
    /// the seal covers _CodeSignature/CodeResources, and ditto is what keeps the bundle
    /// exactly as it is. The two binaries carry their signatures inside and are copied
    /// as files. The copy is staged beside `destination` and swapped in only once
    /// complete, so a failure leaves any existing runtime and `<destination>.previous`
    /// untouched and leaves no half tree behind.
    @discardableResult
    static func installTree(service: String, bin: String, _ destination: String, _ log: Log) throws -> String {
        let destination = tree(destination)
        try recoverInterrupted(destination, log)
        let staging = try stageTree(service: service, bin: bin, destination, log)
        defer { removeTree(staging) }
        return try commitTree(staging, to: destination, log)
    }

    private static func copyComponents(service: String, bin: String, _ destination: String, _ log: Log) throws {
        let target = join(destination, serviceName)
        try makedirs(join(destination, "bin"))
        if FileManager.default.fileExists(atPath: target) {
            do {
                try FileManager.default.removeItem(atPath: target)
            } catch {
                throw EngineError.runtime(error.localizedDescription)
            }
        }
        let copied = tool([ditto, service, target])
        guard copied.status == 0 else {
            throw EngineError.runtime("ditto failed while copying \(serviceName): \(complaint(copied))")
        }
        log("copied \(serviceName)")
        for name in ["node_repl", "node"] {
            let from = join(bin, name), to = join(destination, "bin", name)
            // The contents, the mode and the times: the signature is inside the file.
            guard copyfile(from, to, nil, copyfile_flags_t(COPYFILE_DATA | COPYFILE_STAT)) == 0 else {
                let code = errno
                throw osError(code, access(from, R_OK) == 0 ? to : from)
            }
            guard chmod(to, 0o755) == 0 else { throw osError(errno, to) }
            log("copied bin/\(name)")
        }
    }

    // MARK: where a tree came from

    static func provenanceRecord(origin: [String: Any], app: [String: Any], release: Release,
                                 signature: [String: Any], report: Verification) -> [String: Any] {
        [
            "tool": "codex-computer-use",
            "tool_version": Config.version,
            "fetched_at": Files.stamp("yyyy-MM-dd'T'HH:mm:ss'Z'", utc: true),
            "origin": origin,
            "app": app,
            "feed": ["url": feedURL, "version": release.version, "release_date": release.date,
                     "verified_pin": release.verified] as [String: Any],
            "signature": signature,
            "components": report.components,
            "expected_team_id": expectedTeamID,
        ]
    }

    /// What provenance.json holds for a record.
    static func provenanceText(_ record: [String: Any]) -> String {
        JSON.dumps(record, indent: 2, ensureASCII: true) + "\n"
    }

    static func writeProvenanceFile(_ path: String, _ record: [String: Any]) throws {
        do {
            try provenanceText(record).write(toFile: path, atomically: false, encoding: .utf8)
        } catch {
            throw EngineError.runtime("cannot write \(path): \(error.localizedDescription)")
        }
    }

    static func writeProvenance(_ destination: String, _ record: [String: Any], _ log: Log) throws -> String {
        let path = join(destination, "provenance.json")
        try writeProvenanceFile(path, record)
        log("wrote \(path)")
        return path
    }
}
