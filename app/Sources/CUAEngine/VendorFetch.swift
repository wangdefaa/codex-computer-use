import CryptoKit
import Foundation

/// From the feed to an installed tree: reading the appcast, downloading the archive,
/// checking its signature, and the commands that string these together.
extension Vendor {
    // MARK: the signature over the archive

    /// `base64.b64decode` as Python reads it: characters outside the alphabet are
    /// skipped, and whatever follows complete padding is ignored. nil where Python
    /// raises: text that is not ASCII, or a length no encoding produces.
    static func base64(_ text: String) -> Data? {
        var out = [UInt8](), quad = 0, pads = 0
        var left: UInt8 = 0
        for byte in text.utf8 {
            guard byte < 0x80 else { return nil }
            if byte == UInt8(ascii: "=") {
                if quad >= 2 {
                    pads += 1
                    if quad + pads >= 4 { return Data(out) }
                }
                continue
            }
            let six: UInt8
            switch byte {
            case UInt8(ascii: "A")...UInt8(ascii: "Z"): six = byte - UInt8(ascii: "A")
            case UInt8(ascii: "a")...UInt8(ascii: "z"): six = byte - UInt8(ascii: "a") + 26
            case UInt8(ascii: "0")...UInt8(ascii: "9"): six = byte - UInt8(ascii: "0") + 52
            case UInt8(ascii: "+"): six = 62
            case UInt8(ascii: "/"): six = 63
            default: continue
            }
            pads = 0
            switch quad {
            case 0: left = six
            case 1:
                out.append(left << 2 | six >> 4)
                left = six & 0x0F
            case 2:
                out.append(left << 4 | six >> 2)
                left = six & 0x03
            default:
                out.append(left << 6 | six)
                left = 0
            }
            quad = (quad + 1) & 3
        }
        return quad == 0 ? Data(out) : nil
    }

    static func megabytes(_ bytes: Int) -> String { String(format: "%.0f", Double(bytes) / 1048576.0) }

    /// Whether `signature` (base64) is the Ed25519 signature of the file's bytes
    /// under `publicKey`. A pure function of the three: nothing here knows which key
    /// is OpenAI's, and nothing is installed on its word alone (see `authenticate`).
    ///
    /// The archive is mapped, not read: several hundred megabytes go through the
    /// hash without ever being copied into this process's memory.
    static func ed25519Valid(publicKey: Data, signature encoded: String, file path: String, _ log: Log) -> Bool {
        guard let signature = base64(encoded), publicKey.count == 32, signature.count == 64 else { return false }
        let size = Files.size(path)
        guard size >= 0, !Config.isDirectory(path),
              let message = try? Data(contentsOf: URL(fileURLWithPath: path), options: .alwaysMapped) else { return false }
        log("hashing \(basename(path)) (\(megabytes(size)) MB)")
        log("verifying Ed25519 signature")
        guard let key = try? Curve25519.Signing.PublicKey(rawRepresentation: publicKey) else { return false }
        return key.isValidSignature(signature, for: message)
    }

    /// Proof that an archive passed the Ed25519 check against the pinned key. Only
    /// `authenticate` makes one, and nothing is unpacked for installing without it.
    struct Authenticated {
        let archive: String
        /// What provenance.json records under "signature".
        let report: [String: Any]

        fileprivate init(archive: String, report: [String: Any]) {
            self.archive = archive
            self.report = report
        }
    }

    /// Check the archive against OpenAI's Ed25519 signature.
    ///
    /// There is no way to skip this, and no other key to check against: the key is
    /// the constant above, and a feed entry without a signature is refused.
    static func authenticate(_ release: Release, archive: String, _ log: Log) throws -> Authenticated {
        guard !release.edSignature.isEmpty else {
            throw die("the feed entry for \(basename(archive)) carries no edSignature; refusing to use it")
        }
        let pinned = base64(sparklePublicKey) ?? Data()
        guard ed25519Valid(publicKey: pinned, signature: release.edSignature, file: archive, log) else {
            throw die("Ed25519 verification FAILED for \(basename(archive)).\n"
                + "  The archive does not match OpenAI's signature. Do not use "
                + "it.\n  If OpenAI rotated the Sparkle key, compare\n"
                + "    /usr/libexec/PlistBuddy -c 'Print :SUPublicEDKey' "
                + "/Applications/ChatGPT.app/Contents/Info.plist\n"
                + "  against SPARKLE_PUBKEY_B64 in lib/vendor_fetch.py.")
        }
        log("Ed25519 signature valid")
        return Authenticated(archive: archive, report: ["checked": true, "ok": true, "pubkey": sparklePublicKey,
                                                        "ed_signature": release.edSignature])
    }

    // MARK: the network

    /// What a transfer left behind, filled in from the session's own queue.
    private final class Outcome {
        var body = Data()
        var failure: String?
    }

    private static func session() -> URLSession {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.requestCachePolicy = .reloadIgnoringLocalCacheData
        configuration.urlCache = nil
        return URLSession(configuration: configuration)
    }

    /// "HTTP Error 404: Not Found", as Python's urllib words a refusal.
    private static func httpError(_ status: Int) -> String {
        "HTTP Error \(status): \(HTTPURLResponse.localizedString(forStatusCode: status).capitalized)"
    }

    /// The body at a URL. A variable so that a test can hand in a feed of its own:
    /// no test may read the real one. The feed is not what is trusted; whatever it
    /// names is still checked against the pinned key before it is used.
    static var fetchBytes: (_ url: String, _ timeout: TimeInterval) throws -> Data = { url, timeout in
        guard let address = URL(string: url) else { throw EngineError.runtime("unknown url type: \(repr(url))") }
        var request = URLRequest(url: address, timeoutInterval: timeout)
        request.setValue(userAgent, forHTTPHeaderField: "User-Agent")
        let session = Vendor.session(), outcome = Outcome(), done = DispatchSemaphore(value: 0)
        session.dataTask(with: request) { data, response, error in
            if let error {
                outcome.failure = error.localizedDescription
            } else if let http = response as? HTTPURLResponse, !(200..<300).contains(http.statusCode) {
                outcome.failure = httpError(http.statusCode)
            } else {
                outcome.body = data ?? Data()
            }
            done.signal()
        }.resume()
        done.wait()
        session.finishTasksAndInvalidate()
        if let failure = outcome.failure { throw EngineError.runtime(failure) }
        return outcome.body
    }

    /// One download on its way into the `.part` file.
    private final class Transfer: NSObject, URLSessionDataDelegate {
        let part: String, name: String, url: String, expected: Int, log: Log
        var have: Int
        var read = 0, total = 0
        var descriptor: Int32 = -1
        var started = Date(), last = Date()
        var failure: EngineError?
        let done = DispatchSemaphore(value: 0)

        init(part: String, name: String, url: String, have: Int, expected: Int, log: @escaping Log) {
            self.part = part
            self.name = name
            self.url = url
            self.have = have
            self.expected = expected
            self.log = log
        }

        func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive response: URLResponse,
                        completionHandler: @escaping (URLSession.ResponseDisposition) -> Void) {
            let http = response as? HTTPURLResponse
            if let http, !(200..<300).contains(http.statusCode) {
                failure = Vendor.die("download failed: HTTP \(http.statusCode) for \(url)")
                completionHandler(.cancel)
                return
            }
            if have > 0, http?.statusCode != 206 {
                log("server ignored the range request; restarting the download")
                have = 0
            }
            let declared = http.map { Vendor.int($0.value(forHTTPHeaderField: "Content-Length") ?? "") ?? 0 }
                ?? max(Int(response.expectedContentLength), 0)
            total = declared > 0 ? have + declared : expected
            log("downloading \(name) (\(Vendor.megabytes(total)) MB)")
            descriptor = open(part, O_WRONLY | O_CREAT | (have > 0 ? O_APPEND : O_TRUNC), 0o666)
            guard descriptor >= 0 else {
                failure = Vendor.osError(errno, part)
                completionHandler(.cancel)
                return
            }
            read = have
            started = Date()
            last = started
            completionHandler(.allow)
        }

        func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive data: Data) {
            guard failure == nil, descriptor >= 0 else { return }
            let written = data.withUnsafeBytes { buffer -> Bool in
                var sent = 0
                while sent < buffer.count {
                    let wrote = write(descriptor, buffer.baseAddress! + sent, buffer.count - sent)
                    if wrote <= 0 {
                        if wrote < 0, errno == EINTR { continue }
                        return false
                    }
                    sent += wrote
                }
                return true
            }
            guard written else {
                failure = Vendor.osError(errno, part)
                dataTask.cancel()
                return
            }
            read += data.count
            // A line a second at most.
            let now = Date()
            guard now.timeIntervalSince(last) >= 1.0 else { return }
            last = now
            let megabytes = Double(read) / 1048576.0
            let speed = Double(read - have) / max(now.timeIntervalSince(started), 0.001) / 1048576.0
            if total > 0 {
                log(String(format: "  %5.1f%%  %6.0f MB  %5.1f MB/s", 100.0 * Double(read) / Double(total), megabytes, speed))
            } else {
                log(String(format: "  %6.0f MB  %5.1f MB/s", megabytes, speed))
            }
        }

        func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
            if descriptor >= 0 { close(descriptor) }
            if failure == nil, let error {
                failure = Vendor.die("download failed: \(error.localizedDescription)\n  url: \(url)")
            }
            done.signal()
        }
    }

    /// Stream a URL to disk with a progress line and optional resume. What has
    /// arrived is kept beside the destination as `<name>.part` until it is whole.
    @discardableResult
    static func download(_ url: String, to destination: String, expectedLength: Int = 0, resume: Bool = false,
                         _ log: @escaping Log) throws -> Int {
        let part = destination + ".part"
        let have = resume && Config.isFile(part) ? max(Files.size(part), 0) : 0
        guard let address = URL(string: url) else {
            throw die("download failed: unknown url type: \(repr(url))\n  url: \(url)")
        }
        var request = URLRequest(url: address, timeoutInterval: 60)
        request.setValue(userAgent, forHTTPHeaderField: "User-Agent")
        // The bytes as they are stored: the signature is over those, and so is a range.
        request.setValue("identity", forHTTPHeaderField: "Accept-Encoding")
        if have > 0 {
            request.setValue("bytes=\(have)-", forHTTPHeaderField: "Range")
            log("resuming at \(megabytes(have)) MB")
        }
        let transfer = Transfer(part: part, name: basename(destination), url: url, have: have,
                                expected: expectedLength, log: log)
        let configuration = URLSessionConfiguration.ephemeral
        configuration.requestCachePolicy = .reloadIgnoringLocalCacheData
        configuration.urlCache = nil
        let session = URLSession(configuration: configuration, delegate: transfer, delegateQueue: nil)
        session.dataTask(with: request).resume()
        transfer.done.wait()
        session.finishTasksAndInvalidate()
        if let failure = transfer.failure { throw failure }

        let size = max(Files.size(part), 0)
        if expectedLength != 0, size != expectedLength {
            throw die("size mismatch: got \(size) bytes, the feed declared \(expectedLength).\n"
                + "  The download looks truncated; try again.")
        }
        try move(part, destination)
        log("downloaded \(megabytes(size)) MB to \(destination)")
        return size
    }

    // MARK: the commands

    /// What `fetch-vendor` is told, as the Python engine's argument parser reads it.
    struct Options {
        var verified = false
        var latest = false
        var version: String?
        var arch: String?
        var dest = ""
        var force = false
        var archiveDir: String?
        var list = false
        var dryRun = false
        var resume = false

        init(_ argv: [String] = [], defaultDest: String? = nil) throws {
            dest = Vendor.given(defaultDest) ?? Config.vendorHomeTree
            var rest = argv[...]
            while let argument = rest.popFirst() {
                var flag = argument, attached: String?
                if argument.hasPrefix("--"), let equals = argument.firstIndex(of: "=") {
                    flag = String(argument[..<equals])
                    attached = String(argument[argument.index(after: equals)...])
                }
                func value() throws -> String {
                    if let given = attached ?? rest.popFirst() { return given }
                    throw Vendor.die("error: argument \(flag): expected one argument")
                }
                switch flag {
                case "--verified": verified = true
                case "--latest": latest = true
                case "--version": version = try value()
                case "--arch": arch = try value()
                case "--dest": dest = try value()
                case "--force": force = true
                case "--archive-dir": archiveDir = try value()
                case "--list": list = true
                case "--dry-run": dryRun = true
                case "--resume": resume = true
                default: throw Vendor.die("error: unrecognized arguments: \(argument)")
                }
            }
        }
    }

    /// A value Python would call true: there, and not empty.
    static func given(_ text: String?) -> String? { text.flatMap { $0.isEmpty ? nil : $0 } }

    /// What `--fetch-vendor` and `--vendor-list` run. Returns what the Python engine
    /// prints; what it writes to stderr on the way goes to `log`.
    static func main(_ argv: [String], defaultDest: String? = nil, _ log: @escaping Log) throws -> String {
        let options = try Options(argv, defaultDest: defaultDest)
        return try feed(options, arch: given(options.arch) ?? feedArch(), log)
    }

    /// List the feed, or pick a build from it, download it and extract it.
    static func feed(_ options: Options, arch: String, _ log: @escaping Log) throws -> String {
        let releases = try readFeed(log)
        if options.list { return listing(releases, arch: arch) }
        let release = try chooseRelease(options, releases, arch: arch, log)
        let archiveDir = given(options.archiveDir) ?? targetDirForArchive()
        let archive = join(archiveDir, basename(release.url))
        if options.dryRun { return plan(options, release, archive: archive) }
        try makedirs(archiveDir)
        if Config.isFile(archive), Files.size(archive) == release.length {
            log("reusing \(archive)")
        } else {
            try download(release.url, to: archive, expectedLength: release.length, resume: options.resume, log)
        }
        return try runExtraction(options, release, archive: archive, log)
    }

    static func readFeed(_ log: Log) throws -> [Release] {
        log("reading \(feedURL)")
        let releases: [Release]
        do {
            releases = try parseAppcast(try fetchBytes(feedURL, 60))
        } catch {
            throw die("could not read the appcast: \((error as? EngineError)?.message ?? error.localizedDescription)\n"
                + "  If the Codex desktop app is already installed, copy its runtime with --install-vendor.")
        }
        guard !releases.isEmpty else { throw die("the appcast contained no releases") }
        return releases
    }

    static func chooseRelease(_ options: Options, _ releases: [Release], arch: String, _ log: Log) throws -> Release {
        let chosen = [("--latest", options.latest), ("--verified", options.verified),
                      ("--version", given(options.version) != nil)].filter(\.1).map(\.0)
        guard chosen.count <= 1 else {
            throw die("\(chosen.joined(separator: " and ")) cannot be combined; pick one source")
        }
        let release = try selectRelease(releases, arch: arch, version: options.version, latest: options.latest)
        log("build \(release.version) (\(release.build.isEmpty ? "?" : release.build)), published \(release.day), "
            + "\(megabytes(release.length)) MB")
        if release.verified { log("this build is in the project's verified list") }
        return release
    }

    /// What `--vendor-list` prints.
    static func listing(_ releases: [Release], arch: String) -> String {
        var lines = [
            "feed: \(feedURL)",
            "host architecture: \(machine()) (feed token: \(arch))",
            "",
            [padded("", 3), padded("version", 18), padded("build", 8), padded("published", 18), "      size"]
                .joined(separator: " ") + "  arch",
        ]
        let verified = Set(verifiedVersions.map(\.version))
        for release in releases {
            let matches = archMatches(release, arch)
            var marks: [String] = []
            if verified.contains(release.version) { marks.append("verified") }
            if !matches { marks.append("other-arch") }
            lines.append([padded(matches ? "<-" : "", 3), padded(release.version, 18), padded(release.build, 8),
                          padded(release.day, 18), String(format: "%9.0fM", Double(release.length) / 1048576.0)]
                .joined(separator: " ") + "  " + (release.arch.isEmpty ? "?" : release.arch)
                + (marks.isEmpty ? "" : "  [" + marks.joined(separator: ", ") + "]"))
        }
        return lines.joined(separator: "\n")
    }

    static func targetDirForArchive() -> String {
        given(Config.environment["CUA_FETCH_ARCHIVE_DIR"]) ?? join(tempDir(), "codex-computer-use-archives")
    }

    /// What would happen, without downloading or writing anything.
    static func plan(_ options: Options, _ release: Release, archive: String) -> String {
        JSON.dumps([
            "action": "dry-run",
            "archive": archive,
            "version": release.version,
            "build": release.build,
            "url": release.url,
            "bytes": release.length,
            "arch": release.arch,
            "dest": destination(options.dest),
            "signature": "ed25519 (pin \(sparklePublicKey.prefix(16))...)",
            "verified_pin": release.verified,
        ] as [String: Any], indent: 2, ensureASCII: true)
    }

    // MARK: from an archive to a tree

    /// `json.dumps(indent=2)` of a flat object, its keys in the order given.
    static func ordered(_ pairs: [(String, Any?)]) -> String {
        "{\n" + pairs.map { "  " + JSON.quoted($0.0, ensureASCII: true) + ": " + JSON.dumps($0.1, ensureASCII: true) }
            .joined(separator: ",\n") + "\n}"
    }

    /// After the download: authenticate, extract, stage, verify, commit, record.
    static func runExtraction(_ options: Options, _ release: Release, archive: String, _ log: Log) throws -> String {
        let destination = tree(options.dest)
        do {
            try recoverInterrupted(destination, log)
        } catch {
            throw die((error as? EngineError)?.message ?? error.localizedDescription)
        }
        let existing = join(destination, serviceName)
        if Config.isDirectory(existing), !options.force {
            throw die("\(existing) already exists; pass --force to replace it")
        }

        let proof = try authenticate(release, archive: archive, log)
        let (staging, origin, app) = try stageFromArchive(proof, release, destination: destination, log)
        defer { removeTree(staging) }

        log("re-verifying the staged tree")
        let report = verifyTree(staging, log)
        guard report.ok else {
            throw die("the staged tree failed verification:\n  - " + report.errors.joined(separator: "\n  - "))
        }
        let record = provenanceRecord(origin: origin, app: app, release: release, signature: proof.report, report: report)
        do {
            try writeProvenanceFile(join(staging, "provenance.json"), record)
            try commitTree(staging, to: destination, log)
        } catch {
            throw die((error as? EngineError)?.message ?? error.localizedDescription)
        }
        let provenance = join(destination, "provenance.json")
        log("wrote \(provenance)")
        return ordered([
            ("ok", true),
            ("dest", destination),
            ("version", app["version"]),
            ("build", app["build"]),
            ("bundle_id", app["bundle_id"]),
            ("signature_verified", proof.report["checked"] ?? false),
            ("provenance", provenance),
        ])
    }

    /// A folder of this run's own under the temporary one, as `tempfile.mkdtemp` makes it.
    static func makeWorkdir() throws -> String {
        let template = join(tempDir(), "fetch-vendor-XXXXXXXX")
        var name = Array(template.utf8CString)
        guard mkdtemp(&name) != nil else { throw osError(errno, template) }
        return String(cString: name)
    }

    /// Unpack the archive, check what is in it, and stage it beside `destination`.
    /// Nothing at `destination` or `<destination>.previous` is touched. Only an archive
    /// that was authenticated gets here.
    private static func stageFromArchive(_ proof: Authenticated, _ release: Release, destination: String,
                                         _ log: Log) throws -> (staging: String, origin: [String: Any], app: [String: Any]) {
        let workdir = try makeWorkdir()
        defer { removeTree(workdir) }
        let source = try checkedSource(archive: proof.archive, workdir: workdir, release, log)
        do {
            let staging = try stageTree(service: join(source.app, serviceRel), bin: join(source.app, cuaRel, "bin"),
                                        destination, log)
            return (staging, source.origin, source.info)
        } catch {
            throw die((error as? EngineError)?.message ?? error.localizedDescription)
        }
    }

    /// Unpack an archive into `workdir` and check what came out: a Codex build, the
    /// one the feed promised, every component signed by OpenAI. Nothing is copied
    /// anywhere else from here, and a caller gets nothing to copy when a check fails.
    static func checkedSource(archive: String, workdir: String, _ release: Release,
                              _ log: Log) throws -> (app: String, origin: [String: Any], info: [String: Any]) {
        let sourceApp = try extractFromZip(archive, workdir, log)
        let origin: [String: Any] = ["kind": "archive", "path": archive, "url": release.url]
        let info = try checkSourceApp(sourceApp, release, log)
        log("verifying code signatures")
        let report = verifyTreeFromApp(sourceApp, log)
        guard report.ok else {
            throw die("code signature verification failed:\n  - " + report.errors.joined(separator: "\n  - "))
        }
        return (sourceApp, origin, info)
    }

    /// Confirm the bundle is a Codex build, and the one the feed promised.
    static func checkSourceApp(_ sourceApp: String, _ release: Release, _ log: Log) throws -> [String: Any] {
        let info = Config.bundleInfo(sourceApp)
        let bundle = info["CFBundleIdentifier"], version = info["CFBundleShortVersionString"]
        let build = info["CFBundleVersion"]
        func shown(_ value: Any?) -> String { JSON.truthy(value) ? str(value) : "?" }
        log("source app: \(shown(bundle)) version \(shown(version)) (build \(shown(build)))")
        guard bundle as? String == expectedBundleID else {
            throw die("unexpected bundle identifier \(repr(any: bundle)); expected \(repr(expectedBundleID)).\n"
                + "  This does not look like a Codex build.")
        }
        let expected = release.version
        let same = version == nil || [String(), expected].contains((version as? String) ?? "\u{0}")
        if expected != "(local archive)", !same {
            throw die("version mismatch: archive contains \(str(version)), the feed said \(expected)")
        }
        return ["bundle_id": bundle ?? NSNull(), "version": version ?? NSNull(), "build": build ?? NSNull()]
    }
}
