import CryptoKit
import Foundation

/// The runtime's part of `cua --selftest`: the feed, the signature over an archive,
/// what comes out of one, and trees put in place and put back.
///
/// Nothing here reads the real feed, downloads from anywhere, or goes near the
/// runtime the user has. The feed is a fixture, every address is a file in the
/// scratch folder, HOME is a folder there too, and what would stop the service is a
/// closure that only counts. Nothing in it is OpenAI's, so no check of a code
/// signature can pass: what is tested is that each one refuses.
extension SelfTest {
    private static let verifiedVersion = "26.1120.50957"
    private static let archiveName = "ChatGPT-darwin-arm64-26.1120.50957.zip"

    static func vendor(_ scratch: String) {
        let root = scratch + "/vendor"
        try? FileManager.default.createDirectory(atPath: root, withIntermediateDirectories: true)
        let names = ["HOME", "CODEX_APP_PATH", "CUA_FETCH_ARCHIVE_DIR"]
        let kept = names.map { ($0, Config.environment[$0]) }
        setenv("HOME", root + "/home", 1)
        setenv("CODEX_APP_PATH", root + "/installed/ChatGPT.app", 1)
        setenv("CUA_FETCH_ARCHIVE_DIR", root + "/archives", 1)
        let (fetch, retire) = (Vendor.fetchBytes, Vendor.retire)
        Vendor.fetchBytes = { _, _ in throw EngineError.runtime("no feed is read from a test") }
        Vendor.retire = { _ in }
        defer {
            Vendor.fetchBytes = fetch
            Vendor.retire = retire
            for (name, value) in kept {
                if let value { setenv(name, value, 1) } else { unsetenv(name) }
            }
        }
        vendorText(root)
        vendorFeed(root)
        vendorSignature(root)
        vendorArchive(root)
        vendorTrees(root)
        vendorCommands(root)
    }

    // MARK: fixtures

    private static func put(_ path: String, _ text: String, mode: mode_t = 0o644) {
        try? FileManager.default.createDirectory(atPath: Vendor.dirname(path), withIntermediateDirectories: true)
        FileManager.default.createFile(atPath: path, contents: Data(text.utf8))
        chmod(path, mode)
    }

    private static func plist(_ path: String, _ held: [String: Any]) {
        try? FileManager.default.createDirectory(atPath: Vendor.dirname(path), withIntermediateDirectories: true)
        (held as NSDictionary).write(toFile: path, atomically: true)
    }

    /// A service bundle as far as its files go. It is not OpenAI's and not signed.
    private static func fakeService(_ bundle: String, version: String = "1.2.3") {
        plist(bundle + "/Contents/Info.plist", ["CFBundleIdentifier": Config.cuaBundleID, "CFBundleName": "Codex Computer Use",
                                                "CFBundleShortVersionString": version, "CFBundleVersion": "7"])
        put(bundle + "/Contents/MacOS/SkyComputerUseService", "#!/bin/sh\nexit 0\n", mode: 0o755)
        put(bundle + "/Contents/Resources/note.txt", "a resource\n")
    }

    /// A runtime tree: the service bundle and the two binaries, and a mark to know it by.
    private static func fakeTree(_ tree: String, mark: String, node: Bool = true) {
        fakeService(tree + "/" + Vendor.serviceName)
        put(tree + "/bin/node_repl", "#!/bin/sh\necho repl \(mark)\n", mode: 0o755)
        if node { put(tree + "/bin/node", "#!/bin/sh\necho node \(mark)\n", mode: 0o700) }
        put(tree + "/mark", mark)
    }

    /// The Codex app as the feed ships it and as it sits in /Applications.
    private static func fakeCodexApp(_ app: String, bundleID: String = Config.codexBundleID) {
        plist(app + "/Contents/Info.plist", ["CFBundleIdentifier": bundleID, "CFBundleShortVersionString": verifiedVersion,
                                             "CFBundleVersion": "30866"])
        put(app + "/Contents/MacOS/ChatGPT", "the app itself\n", mode: 0o755)
        let node = app + "/" + Vendor.cuaRel
        put(node + "/bin/node", "#!/bin/sh\necho node\n", mode: 0o755)
        put(node + "/bin/node_repl", "#!/bin/sh\necho repl\n", mode: 0o755)
        put(node + "/bin/extra", "not part of the runtime\n")
        put(node + "/lib/node_modules/other/index.js", "// not part of the runtime\n")
        fakeService(app + "/" + Vendor.serviceRel)
    }

    private static func mark(_ tree: String) -> String { Files.text(tree + "/mark") ?? "(none)" }

    /// A file as an address a download can be pointed at.
    private static func address(_ path: String) -> String { URL(fileURLWithPath: path).absoluteString }

    /// What a step stopped with, or nil when it went through.
    private static func died(_ step: () throws -> Void) -> String? {
        do { try step(); return nil } catch { return (error as? EngineError)?.message ?? error.localizedDescription }
    }

    private static func feed(_ items: String) -> Data {
        Data("""
            <?xml version="1.0" encoding="utf-8"?>
            <rss version="2.0" xmlns:sparkle="\(Vendor.sparkleNamespace)">
              <channel>
                <title>Codex</title>
            \(items)
              </channel>
            </rss>
            """.utf8)
    }

    private static func item(_ version: String, build: String, date: String?, arch: String?, url: String,
                             length: String = "1048576", signature: String? = "AAAA", system: String? = nil) -> String {
        """
                <item>
                  <title>\(version)</title>
                  <sparkle:version>\(build)</sparkle:version>
                  \(date.map { "<pubDate>\($0)</pubDate>" } ?? "")
                  \(system.map { "<sparkle:minimumSystemVersion>\($0)</sparkle:minimumSystemVersion>" } ?? "")
                  \(arch.map { "<sparkle:hardwareRequirements>\($0)</sparkle:hardwareRequirements>" } ?? "")
                  <enclosure url="\(url)" length="\(length)" \(signature.map { "sparkle:edSignature=\"\($0)\"" } ?? "")/>
                </item>
        """
    }

    private static let host = "https://example.invalid/codex-app-prod/"

    /// A feed as OpenAI's reads, with the things a feed may also hold.
    private static func fixtureFeed() -> Data {
        feed([
            item("26.1001.1", build: "29000", date: "Thu, 01 Oct 2026 12:00:00 +0000", arch: "arm64",
                 url: host + "ChatGPT-darwin-arm64-26.1001.1.zip"),
            item(verifiedVersion, build: "30866", date: "Fri, 20 Nov 2026 18:22:11 +0000", arch: "ARM64",
                 url: host + archiveName, length: "662700032", signature: "c2lnbmVk", system: "14.0"),
            item("26.1201.7", build: "31000", date: "Tue, 01 Dec 2026 09:00:00 -0800", arch: nil,
                 url: host + "ChatGPT-darwin-arm64-26.1201.7.zip"),
            item("26.1201.7", build: "31001", date: "Tue, 01 Dec 2026 17:00:00 GMT", arch: "x64",
                 url: host + "ChatGPT-darwin-x64-26.1201.7.zip"),
            item("26.0.0", build: "1", date: "sometime", arch: "arm64", url: host + "old.zip", signature: nil),
            "    <item><title>no enclosure</title></item>",
            "    <item><title>no address</title><enclosure length=\"5\"/></item>",
            "    <item xmlns:s=\"\(Vendor.sparkleNamespace)\"><title>\n 26.900.1 </title><s:version>9</s:version>"
                + "<enclosure url=\"\(host)ChatGPT-darwin-arm64-26.900.1.zip\" length=\"lots\" s:edSignature=\"\"/></item>",
        ].joined(separator: "\n"))
    }

    // MARK: paths, numbers and text as Python has them

    private static func vendorText(_ root: String) {
        check("a path is spelled the way os.path spells it",
              Vendor.normpath("/a//b/./c/../d/") == "/a/b/d" && Vendor.normpath("") == "." && Vendor.normpath("//a") == "//a"
                && Vendor.normpath("///a/") == "/a" && Vendor.normpath("a/../..") == ".." && Vendor.abspath("/x/../y") == "/y"
                && Vendor.basename("/a/b.zip") == "b.zip" && Vendor.basename("b") == "b" && Vendor.dirname("/a/b") == "/a"
                && Vendor.dirname("/a") == "/" && Vendor.dirname("a") == "" && Vendor.join("/a/", "b", "c") == "/a/b/c"
                && Vendor.join("/a", "/b") == "/b" && Vendor.previousTree("/a/b//") == "/a/b.previous")
        try? FileManager.default.createDirectory(atPath: root + "/real/inner", withIntermediateDirectories: true)
        try? FileManager.default.createSymbolicLink(atPath: root + "/link", withDestinationPath: "real")
        let real = Vendor.realpath(root + "/real")
        check("links are followed, and what is not there is kept as it is written",
              Vendor.realpath(root + "/link/inner/../inner") == real + "/inner"
                && Vendor.realpath(root + "/link/missing/x/..") == real + "/missing", Vendor.realpath(root + "/link/inner"))
        check("a value is quoted in a message the way %r quotes it",
              Vendor.repr("a") == "'a'" && Vendor.repr("it's") == "\"it's\"" && Vendor.repr(nil) == "None"
                && Vendor.repr("a\n'\"\\") == "'a\\n\\'\"\\\\'" && Vendor.repr(any: 5) == "5" && Vendor.str(nil) == "None")
        check("a number is read the way int() reads it",
              Vendor.int(" 42 ") == 42 && Vendor.int("+7") == 7 && Vendor.int("-1_000") == -1000 && Vendor.int("1__0") == nil
                && Vendor.int("4.5") == nil && Vendor.int("") == nil && Vendor.int("lots") == nil)
        check("base64 is read the way Python reads it: strays skipped, nothing after the padding",
              Vendor.base64("QUJD") == Data("ABC".utf8) && Vendor.base64("QUI=") == Data("AB".utf8)
                && Vendor.base64("QU JD\n") == Data("ABC".utf8) && Vendor.base64("QQ==QUJD") == Data("A".utf8)
                && Vendor.base64("") == Data() && Vendor.base64("QUJ") == nil && Vendor.base64("Q") == nil
                && Vendor.base64("QUJDé") == nil)
        check("an RFC 2822 date is a moment, whatever zone it is written in",
              Vendor.epoch("Fri, 20 Nov 2026 18:22:11 +0000") == 1_795_198_931
                && Vendor.epoch("20 Nov 2026 10:22:11 -0800") == 1_795_198_931
                && Vendor.epoch("Fri,20 November 2026 18:22 GMT") == 1_795_198_920
                && Vendor.epoch("Thu, 01 Jan 1970 00:00:00 GMT") == 0 && Vendor.epoch("Thursday, 01-Jan-70 00:00:01 GMT") == 1,
              "\(String(describing: Vendor.epoch("Fri,20 November 2026 18:22 GMT")))")
        check("and what is not a date is none",
              Vendor.epoch("sometime") == nil && Vendor.epoch("") == nil && Vendor.epoch("Mon, 31 Feb 2026 00:00:00 GMT") == nil
                && Vendor.epoch("Fri, 20 Nov 2026 25:00:00 GMT") == nil && Vendor.epoch("20 Nov 2026") == nil)
    }

    // MARK: the feed

    private static func vendorFeed(_ root: String) {
        let releases = (try? Vendor.parseAppcast(fixtureFeed())) ?? []
        check("the feed is read newest first, undated builds last, and an item with nothing to download is left out",
              releases.map(\.build) == ["31000", "31001", "30866", "29000", "1", "9"],
              releases.map(\.build).joined(separator: " "))
        let verified = releases.first { $0.build == "30866" } ?? Vendor.Release()
        check("a build carries its version, date, size, signature and what it needs",
              verified.version == verifiedVersion && verified.date == "Fri, 20 Nov 2026 18:22:11 +0000"
                && verified.minimumSystem == "14.0" && verified.arch == "ARM64" && verified.length == 662_700_032
                && verified.edSignature == "c2lnbmVk" && verified.url == host + archiveName && !verified.verified,
              JSON.dumps(verified.plain))
        let other = releases.last ?? Vendor.Release()
        check("Sparkle's elements are known by their namespace, whatever prefix the feed gives it",
              other.version == "26.900.1" && other.build == "9" && other.length == 0 && other.edSignature.isEmpty
                && other.arch.isEmpty, JSON.dumps(other.plain))
        check("what is not XML is not a feed",
              (try? Vendor.parseAppcast(Data("<rss><channel>".utf8))) == nil && (try? Vendor.parseAppcast(Data())) == nil
                && (try? Vendor.parseAppcast(Data("not xml".utf8))) == nil)
        check("a build is for an architecture by what it declares, else by its file name",
              Vendor.archMatches(verified, "arm64") && !Vendor.archMatches(verified, "x64")
                && Vendor.archMatches(releases[0], "arm64") && !Vendor.archMatches(releases[0], "x64")
                && Vendor.archMatches(releases[1], "X64") && !Vendor.archMatches(releases[1], "arm64"))

        func picked(_ version: String? = nil, latest: Bool = false, arch: String = "arm64",
                    from pool: [Vendor.Release]? = nil) -> (Vendor.Release?, String) {
            do {
                return (try Vendor.selectRelease(pool ?? releases, arch: arch, version: version, latest: latest), "")
            } catch {
                return (nil, (error as? EngineError)?.message ?? "\(error)")
            }
        }
        check("with nothing asked for, the newest build on the project's verified list is taken, and marked",
              picked().0?.build == "30866" && picked().0?.verified == true)
        check("the newest build, a version and a build number can each be asked for",
              picked(latest: true).0?.build == "31000" && picked(latest: true).0?.verified == false
                && picked("26.1001.1").0?.build == "29000" && picked("31000").0?.version == "26.1201.7"
                && picked(latest: true, arch: "x64").0?.build == "31001")
        let missing = picked("26.5.5").1
        check("a version the feed does not have is refused with what it does have",
              missing.hasPrefix("fetch-vendor: version '26.5.5' is not in the feed. Newest 5 published for arm64:\n"
                + "    26.1201.7  Tue, 01 Dec 2026  build 31000\n    26.1120.50957  Fri, 20 Nov 2026  build 30866\n")
                && missing.hasSuffix("\n    26.900.1    build 9"), missing)
        check("so is an architecture the feed does not publish",
              picked(arch: "riscv").1 == "fetch-vendor: the feed publishes no riscv build (feed architectures: "
                + "?, ARM64, arm64, x64).\n  On a machine that already has Codex installed, copy its runtime "
                + "with --install-vendor.", picked(arch: "riscv").1)
        check("and a feed that no longer has any verified build",
              picked(from: releases.filter { $0.build != "30866" }).1 == "fetch-vendor: none of the verified versions "
                + "(26.1120.50957, 26.924.22138) are still published.\n  The feed only keeps recent builds. Re-run "
                + "with --fetch-vendor latest, or pick one\n  from --vendor-list and certify it by running the smoke test.")

        var said: [String] = []
        func run(_ argv: [String], feed: Data? = nil) -> (out: String, died: String) {
            said = []
            Vendor.fetchBytes = { _, _ in feed ?? fixtureFeed() }
            defer { Vendor.fetchBytes = { _, _ in throw EngineError.runtime("no feed is read from a test") } }
            do { return (try Vendor.main(argv) { said.append($0) }, "") } catch {
                return ("", (error as? EngineError)?.message ?? "\(error)")
            }
        }
        let listed = run(["--list", "--arch", "arm64"]).out.components(separatedBy: "\n")
        check("--vendor-list names the feed and the host, then one line a build",
              listed.count == 10 && listed[0] == "feed: \(Vendor.feedURL)"
                && listed[1] == "host architecture: \(Vendor.machine()) (feed token: arm64)" && listed[2].isEmpty
                && listed[3] == "    version            build    published                size  arch"
                && listed[6] == "<-  26.1120.50957      30866    Fri, 20 Nov 2026         632M  ARM64  [verified]"
                && listed[5] == "    26.1201.7          31001    Tue, 01 Dec 2026           1M  x64  [other-arch]"
                && listed[9] == "<-  26.900.1           9                                   0M  ?",
              listed.joined(separator: "\n     "))
        let planned = run(["--dry-run", "--arch", "arm64"])
        let plan = JSON.object(planned.out) ?? [:]
        check("--dry-run says what would be downloaded and where it would go",
              plan["action"] as? String == "dry-run" && plan["version"] as? String == verifiedVersion
                && plan["build"] as? String == "30866" && plan["bytes"] as? Int == 662_700_032
                && plan["url"] as? String == host + archiveName && plan["archive"] as? String == root + "/archives/" + archiveName
                && plan["dest"] as? String == Vendor.abspath(Config.vendorHomeTree) && plan["verified_pin"] as? Bool == true
                && plan["signature"] as? String == "ed25519 (pin mNfr1v9t63BfgDtl...)" && plan.count == 10, planned.out)
        check("and says on the way which build it settled on",
              said == ["reading \(Vendor.feedURL)", "build 26.1120.50957 (30866), published Fri, 20 Nov 2026, 632 MB",
                       "this build is in the project's verified list"], said.joined(separator: " | "))
        check("having downloaded and written nothing",
              !FileManager.default.fileExists(atPath: root + "/archives")
                && !FileManager.default.fileExists(atPath: Config.vendorHomeTree))
        check("two ways of picking a build cannot both be asked for",
              run(["--latest", "--version", "1"]).died == "fetch-vendor: --latest and --version cannot be combined; pick one source"
                && run(["--latest", "--verified", "--version=1"]).died
                    == "fetch-vendor: --latest and --verified and --version cannot be combined; pick one source"
                && run(["--nope"]).died == "fetch-vendor: error: unrecognized arguments: --nope")
        Vendor.fetchBytes = { _, _ in throw EngineError.runtime("the network is down") }
        let unread = died { _ = try Vendor.readFeed { _ in } } ?? ""
        Vendor.fetchBytes = { _, _ in throw EngineError.runtime("no feed is read from a test") }
        check("a feed that cannot be read, or holds nothing, stops it there",
              unread == "fetch-vendor: could not read the appcast: the network is down\n"
                + "  If the Codex desktop app is already installed, copy its runtime with --install-vendor."
                && run(["--list"], feed: feed("")).died == "fetch-vendor: the appcast contained no releases"
                && run(["--list"], feed: Data("<rss>".utf8)).died.hasPrefix("fetch-vendor: could not read the appcast: "),
              unread)
    }

    // MARK: the signature

    private static func hex(_ text: String) -> Data {
        var bytes = [UInt8](), digits = Array(text.utf8)
        while digits.count >= 2 {
            bytes.append(UInt8(String(decoding: digits.prefix(2), as: UTF8.self), radix: 16) ?? 0)
            digits.removeFirst(2)
        }
        return Data(bytes)
    }

    /// RFC 8032, section 7.1: (public key, message, signature).
    private static let rfc8032 = [
        ("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a", "",
         "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"),
        ("3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c", "72",
         "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00"),
        ("fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025", "af82",
         "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a"),
    ]

    private static func vendorSignature(_ root: String) {
        let folder = root + "/signed"
        try? FileManager.default.createDirectory(atPath: folder, withIntermediateDirectories: true)
        var said: [String] = []
        func valid(_ key: Data, _ signature: Data, _ path: String) -> Bool {
            Vendor.ed25519Valid(publicKey: key, signature: signature.base64EncodedString(), file: path) { said.append($0) }
        }
        var passed: [Bool] = []
        for (number, vector) in rfc8032.enumerated() {
            let path = folder + "/rfc-\(number)"
            FileManager.default.createFile(atPath: path, contents: hex(vector.1))
            passed.append(valid(hex(vector.0), hex(vector.2), path))
        }
        check("the RFC 8032 test vectors verify, the empty message included", passed == [true, true, true], "\(passed)")
        let (key, message, signature) = (hex(rfc8032[2].0), folder + "/rfc-2", hex(rfc8032[2].2))
        var flipped = signature
        flipped[40] ^= 1
        FileManager.default.createFile(atPath: folder + "/changed", contents: Data([0xAF, 0x83]))
        check("a changed message, a changed signature, a short one and another key's each fail",
              !valid(key, signature, folder + "/changed") && !valid(key, flipped, message)
                && !valid(key, signature.prefix(63), message) && !valid(key, signature + Data([0]), message)
                && !valid(hex(rfc8032[1].0), signature, message) && valid(key, signature, message))
        check("so do a key of the wrong size, a signature that is not base64, and a file that is not there",
              !valid(key.prefix(31), signature, message) && !valid(Data(), signature, message)
                && !Vendor.ed25519Valid(publicKey: key, signature: "not base64!", file: message) { _ in }
                && !Vendor.ed25519Valid(publicKey: key, signature: "", file: message) { _ in }
                && !valid(key, signature, folder + "/missing") && !valid(key, signature, folder))

        // A key pair of this run's own, and a file larger than one read of it would be.
        let secret = Curve25519.Signing.PrivateKey()
        var bytes = Data(count: 3 * Vendor.chunk + 17)
        for at in stride(from: 0, to: bytes.count, by: 4099) { bytes[at] = UInt8(truncatingIfNeeded: at) }
        let large = folder + "/large.zip"
        FileManager.default.createFile(atPath: large, contents: bytes)
        let own = (try? secret.signature(for: bytes)) ?? Data()
        said = []
        let accepted = valid(secret.publicKey.rawRepresentation, own, large)
        check("a file of several megabytes verifies against the key that signed it, and says what it is doing",
              accepted && said == ["hashing large.zip (3 MB)", "verifying Ed25519 signature"], said.joined(separator: " | "))
        _ = Files.append("x", to: large)
        check("and no longer does once a byte is added to it", !valid(secret.publicKey.rawRepresentation, own, large))

        var release = Vendor.Release()
        release.url = host + archiveName
        let unsigned = died { _ = try Vendor.authenticate(release, archive: message) { _ in } } ?? "(accepted)"
        check("a feed entry without a signature is refused outright",
              unsigned == "fetch-vendor: the feed entry for rfc-2 carries no edSignature; refusing to use it", unsigned)
        // Signed, and validly, but by this test's key: only OpenAI's counts.
        FileManager.default.createFile(atPath: large, contents: bytes)
        release.edSignature = own.base64EncodedString()
        said = []
        let foreign = died { _ = try Vendor.authenticate(release, archive: large) { said.append($0) } } ?? "(accepted)"
        check("an archive is held against the pinned key and no other: one signed by anybody else is refused",
              valid(secret.publicKey.rawRepresentation, own, large)
                && foreign == "fetch-vendor: Ed25519 verification FAILED for large.zip.\n"
                    + "  The archive does not match OpenAI's signature. Do not use it.\n"
                    + "  If OpenAI rotated the Sparkle key, compare\n"
                    + "    /usr/libexec/PlistBuddy -c 'Print :SUPublicEDKey' /Applications/ChatGPT.app/Contents/Info.plist\n"
                    + "  against SPARKLE_PUBKEY_B64 in lib/vendor_fetch.py."
                && !said.contains("Ed25519 signature valid"), foreign)
        check("the pinned key is the one the Codex app carries",
              Vendor.sparklePublicKey == "mNfr1v9t63BfgDtlw4C8lRvSY6uMggIXABDOCi3tS6k="
                && Vendor.base64(Vendor.sparklePublicKey)?.count == 32 && Vendor.expectedTeamID == "2DC432GLL2")
    }

    // MARK: the archive

    private static func vendorArchive(_ root: String) {
        let files = FileManager.default
        let built = root + "/built/" + Vendor.feedAppName, shipped = root + "/shipped"
        fakeCodexApp(built)
        try? files.createDirectory(atPath: shipped, withIntermediateDirectories: true)
        let archive = shipped + "/" + archiveName
        let zipped = Shell.run([Vendor.ditto, "-c", "-k", "--norsrc", "--noextattr", "--noqtn", "--keepParent", built, archive], timeout: 120)
        guard zipped?.status == 0 else {
            check("an archive of a made-up app can be built", false)
            return
        }
        var said: [String] = []
        let log: Vendor.Log = { said.append($0) }
        let workdir = root + "/unpacked"
        try? files.createDirectory(atPath: workdir, withIntermediateDirectories: true)
        let app = try? Vendor.extractFromZip(archive, workdir, log)
        let service = Vendor.feedAppName + "/" + Vendor.serviceRel + "/Contents/"
        let unpacked = VendorDump.files(under: workdir)
        check("only the runtime's pieces are taken out of the archive, not the app around them",
              app == workdir + "/" + Vendor.feedAppName && said == ["extracting the runtime from \(archiveName)"]
                && unpacked == [Vendor.feedAppName + "/Contents/Info.plist",
                                Vendor.feedAppName + "/" + Vendor.cuaRel + "/bin/node",
                                Vendor.feedAppName + "/" + Vendor.cuaRel + "/bin/node_repl",
                                service + "Info.plist", service + "MacOS/SkyComputerUseService", service + "Resources/note.txt"]
                && files.isExecutableFile(atPath: workdir + "/" + Vendor.feedAppName + "/" + Vendor.cuaRel + "/bin/node_repl"),
              unpacked.joined(separator: "\n     "))
        put(shipped + "/not.zip", "this is not an archive")
        let broken = died { _ = try Vendor.extractFromZip(shipped + "/not.zip", workdir, log) } ?? "(unpacked)"
        check("what is not an archive is said not to be one",
              broken.hasPrefix("fetch-vendor: unzip failed (") && broken.hasSuffix("\n  is \(shipped)/not.zip a Codex app archive?"),
              broken)

        var release = Vendor.Release()
        release.version = verifiedVersion
        release.url = address(archive)
        release.length = Files.size(archive)
        said = []
        let info = try? Vendor.checkSourceApp(built, release, log)
        check("the app in the archive must be Codex, in the version the feed promised",
              info?["bundle_id"] as? String == Config.codexBundleID && info?["version"] as? String == verifiedVersion
                && info?["build"] as? String == "30866"
                && said == ["source app: com.openai.codex version 26.1120.50957 (build 30866)"], said.joined())
        var promised = release
        promised.version = "9.9"
        fakeCodexApp(root + "/built/Other.app", bundleID: "com.openai.chat")
        let wrong = [died { _ = try Vendor.checkSourceApp(built, promised, log) },
                     died { _ = try Vendor.checkSourceApp(root + "/built/Other.app", release, log) },
                     died { _ = try Vendor.checkSourceApp(root + "/built/Missing.app", release, log) }].map { $0 ?? "(accepted)" }
        check("another version, another app, and no app at all are each refused",
              wrong == ["fetch-vendor: version mismatch: archive contains 26.1120.50957, the feed said 9.9",
                        "fetch-vendor: unexpected bundle identifier 'com.openai.chat'; expected 'com.openai.codex'.\n"
                            + "  This does not look like a Codex build.",
                        "fetch-vendor: unexpected bundle identifier None; expected 'com.openai.codex'.\n"
                            + "  This does not look like a Codex build."], wrong.joined(separator: " | "))

        let staging = root + "/staging"
        try? files.createDirectory(atPath: staging, withIntermediateDirectories: true)
        said = []
        let staged = died { _ = try Vendor.checkedSource(archive: archive, workdir: staging, release, log) } ?? "(accepted)"
        check("an unpacked app whose pieces are not signed by OpenAI is refused before anything is copied",
              staged.hasPrefix("fetch-vendor: code signature verification failed:\n  - Codex Computer Use.app: "
                + "signature check failed: ") && staged.contains("\n  - bin/node: signature check failed: ")
                && said.last == "verifying code signatures", staged)

        // The whole way from a feed: a download, then the signature, where it ends.
        let secret = Curve25519.Signing.PrivateKey()
        let foreign = ((try? secret.signature(for: Files.read(archive) ?? Data())) ?? Data()).base64EncodedString()
        let destination = root + "/fetched", downloads = root + "/downloads"
        func fetched(_ signature: String?, _ more: [String] = []) -> String {
            let listed = feed(item(verifiedVersion, build: "30866", date: "Fri, 20 Nov 2026 18:22:11 +0000", arch: "arm64",
                                   url: release.url, length: String(release.length), signature: signature))
            said = []
            Vendor.fetchBytes = { _, _ in listed }
            defer { Vendor.fetchBytes = { _, _ in throw EngineError.runtime("no feed is read from a test") } }
            return died {
                _ = try Vendor.main(["--arch", "arm64", "--dest", destination, "--archive-dir", downloads] + more, log)
            } ?? "(installed)"
        }
        let first = fetched(foreign), firstSaid = said
        check("a download whose signature is not OpenAI's ends at the signature: nothing is unpacked or installed",
              first.hasPrefix("fetch-vendor: Ed25519 verification FAILED for \(archiveName).")
                && firstSaid.contains("downloading \(archiveName) (0 MB)")
                && firstSaid.contains("downloaded 0 MB to \(downloads)/\(archiveName)")
                && firstSaid.last == "verifying Ed25519 signature" && !files.fileExists(atPath: destination)
                && Files.read(downloads + "/" + archiveName) == Files.read(archive), first + " | " + firstSaid.joined(separator: " | "))
        let again = fetched(foreign)
        check("an archive already downloaded is used again, and checked again",
              again == first && said.contains("reusing \(downloads)/\(archiveName)")
                && !said.contains { $0.hasPrefix("downloading") }, said.joined(separator: " | "))
        let bare = fetched(nil)
        check("an entry with no signature gets no further either",
              bare == "fetch-vendor: the feed entry for \(archiveName) carries no edSignature; refusing to use it"
                && !files.fileExists(atPath: destination), bare)
        fakeTree(destination, mark: "mine")
        let held = fetched(foreign), heldSaid = said
        let forced = fetched(foreign, ["--force"])
        check("a runtime that is there is replaced only when told to, and survives a download that is refused",
              held == "fetch-vendor: \(destination)/Codex Computer Use.app already exists; pass --force to replace it"
                && !heldSaid.contains { $0.hasPrefix("hashing") } && forced.contains("Ed25519 verification FAILED")
                && mark(destination) == "mine" && !files.fileExists(atPath: destination + ".previous"), held)

        // Downloads, from files.
        let target = downloads + "/copy.zip"
        said = []
        let size = try? Vendor.download(address(archive), to: target, expectedLength: release.length, log)
        check("a download lands whole under its name, by way of a .part beside it",
              size == release.length && Files.read(target) == Files.read(archive)
                && !files.fileExists(atPath: target + ".part")
                && said == ["downloading copy.zip (0 MB)", "downloaded 0 MB to \(target)"], said.joined(separator: " | "))
        let short = died { try Vendor.download(address(archive), to: downloads + "/short.zip", expectedLength: 5, log) } ?? ""
        check("one that is not the size the feed declared is refused, and stays a .part",
              short == "fetch-vendor: size mismatch: got \(release.length) bytes, the feed declared 5.\n"
                + "  The download looks truncated; try again."
                && !short.contains("--resume")
                && files.fileExists(atPath: downloads + "/short.zip.part") && !files.fileExists(atPath: downloads + "/short.zip"),
              short)
        put(downloads + "/again.zip.part", "left over from an earlier try")
        said = []
        _ = try? Vendor.download(address(archive), to: downloads + "/again.zip", expectedLength: release.length, resume: true, log)
        check("a resume the other end does not honour starts over instead of gluing two halves together",
              Files.read(downloads + "/again.zip") == Files.read(archive)
                && said.prefix(2) == ["resuming at 0 MB", "server ignored the range request; restarting the download"],
              said.joined(separator: " | "))
        let nothing = address(shipped + "/nothing.zip")
        let gone = died { try Vendor.download(nothing, to: downloads + "/gone.zip", log) } ?? ""
        check("a download that cannot start says so, with the address",
              gone.hasPrefix("fetch-vendor: download failed: ") && gone.hasSuffix("\n  url: \(nothing)")
                && !files.fileExists(atPath: downloads + "/gone.zip"), gone)
    }

    // MARK: trees

    private static func vendorTrees(_ root: String) {
        let files = FileManager.default
        let work = root + "/trees", tree = work + "/macos", kept = tree + ".previous"
        try? files.createDirectory(atPath: work, withIntermediateDirectories: true)
        var said: [String] = []
        let log: Vendor.Log = { said.append($0) }
        check("nothing is set aside or brought back where there is no runtime",
              (try? Vendor.setAside(tree, log)) == nil && (try? Vendor.restorePrevious(tree, log)) == false
                && said.isEmpty)
        fakeTree(tree, mark: "first")
        let aside = try? Vendor.setAside(tree, log)
        check("the runtime about to be replaced moves to <tree>.previous",
              aside == kept && mark(kept) == "first" && !files.fileExists(atPath: tree)
                && said == ["kept the replaced runtime as \(kept)"], said.joined())
        fakeTree(tree, mark: "second")
        let swapped = (try? Vendor.restorePrevious(tree + "/", log)) == true && mark(tree) == "first" && mark(kept) == "second"
        let back = (try? Vendor.restorePrevious(tree, log)) == true && mark(tree) == "second" && mark(kept) == "first"
        check("restoring swaps the two, and doing it again swaps them back",
              swapped && back && said.suffix(2) == ["restored \(tree)", "restored \(tree)"]
                && ((try? files.contentsOfDirectory(atPath: work)) ?? []).sorted() == ["macos", "macos.previous"])

        let source = work + "/source"
        fakeTree(source, mark: "source")
        said = []
        let placed = try? Vendor.installTree(service: source + "/" + Vendor.serviceName, bin: source + "/bin", tree, log)
        var info = stat()
        let mode = stat(tree + "/bin/node", &info) == 0 ? Int(info.st_mode & 0o777) : 0
        check("installing copies the three pieces in, executable, and keeps the tree it replaces",
              placed == tree && mark(kept) == "second" && !files.fileExists(atPath: tree + "/mark")
                && Files.text(tree + "/bin/node_repl") == "#!/bin/sh\necho repl source\n" && mode == 0o755
                && Files.text(tree + "/" + Vendor.serviceName + "/Contents/Resources/note.txt") == "a resource\n"
                && !files.fileExists(atPath: tree + ".staging")
                && said == ["copied Codex Computer Use.app", "copied bin/node_repl", "copied bin/node",
                            "kept the replaced runtime as \(kept)"], said.joined(separator: " | "))
        fakeTree(work + "/partial", mark: "partial", node: false)
        let partial = died {
            try Vendor.installTree(service: work + "/partial/" + Vendor.serviceName, bin: work + "/partial/bin", tree, log)
        }
        check("a source without all its pieces is refused before anything is moved",
              partial == "missing node in the source runtime" && mark(kept) == "second" && Config.isFile(tree + "/bin/node"))
        put(tree + "/mark", "installed")
        said = []
        let failed = died { try Vendor.installTree(service: work + "/no-such.app", bin: source + "/bin", tree, log) } ?? ""
        check("a copy that fails leaves both the runtime in use and .previous untouched, with no staging left",
              failed.hasPrefix("ditto failed while copying Codex Computer Use.app: ") && mark(tree) == "installed"
                && mark(kept) == "second" && !files.fileExists(atPath: tree + ".staging"), failed)

        // Mid-copy failure after ditto succeeded (unreadable bin/node): no half tree left anywhere.
        let midSource = work + "/mid-source"
        fakeTree(midSource, mark: "mid")
        chmod(midSource + "/bin/node", 0o000)
        let midFirst = work + "/mid-first"
        let midFirstErr = died {
            try Vendor.installTree(service: midSource + "/" + Vendor.serviceName, bin: midSource + "/bin", midFirst, log)
        } ?? ""
        let midReplaceErr = died {
            try Vendor.installTree(service: midSource + "/" + Vendor.serviceName, bin: midSource + "/bin", tree, log)
        } ?? ""
        chmod(midSource + "/bin/node", 0o755)
        check("a mid-copy failure leaves no half tree on a first install and leaves existing trees untouched",
              midFirstErr.contains("Permission denied") && !files.fileExists(atPath: midFirst)
                && !files.fileExists(atPath: midFirst + ".staging") && !files.fileExists(atPath: midFirst + ".previous")
                && midReplaceErr.contains("Permission denied") && mark(tree) == "installed"
                && mark(kept) == "second" && !files.fileExists(atPath: tree + ".staging"),
              "\(midFirstErr) | \(midReplaceErr)")

        // Incomplete trees are never moved to .previous or restored from it.
        let broken = work + "/broken"
        fakeTree(broken, mark: "broken", node: false)
        fakeTree(broken + ".previous", mark: "good-prev")
        let asideBroken = try? Vendor.setAside(broken, log)
        let replacedBroken = try? Vendor.installTree(service: source + "/" + Vendor.serviceName, bin: source + "/bin", broken, log)
        check("an incomplete tree is neither set aside nor allowed to overwrite a complete .previous",
              !Vendor.isCompleteTree(work + "/partial") && Vendor.isCompleteTree(source)
                && asideBroken == nil && replacedBroken == broken && Vendor.isCompleteTree(broken)
                && mark(broken + ".previous") == "good-prev" && !files.fileExists(atPath: broken + ".swap"))
        let halfPrev = work + "/half-prev"
        fakeTree(halfPrev, mark: "current-good")
        fakeTree(halfPrev + ".previous", mark: "half", node: false)
        let restoredHalf = try? Vendor.restorePrevious(halfPrev, log)
        check("an incomplete .previous is refused by restorePrevious and leaves current untouched",
              restoredHalf == false && mark(halfPrev) == "current-good")
        let halfCurrent = work + "/half-current"
        fakeTree(halfCurrent, mark: "half", node: false)
        fakeTree(halfCurrent + ".previous", mark: "good-prev")
        let restoredOverHalf = try? Vendor.restorePrevious(halfCurrent, log)
        check("restoring over an incomplete destination discards it instead of keeping it in .previous",
              restoredOverHalf == true && mark(halfCurrent) == "good-prev"
                && !files.fileExists(atPath: halfCurrent + ".previous") && !files.fileExists(atPath: halfCurrent + ".swap"))

        // Follow-up A: interrupted swap (.swap and .previous.old) recovery.
        let recInstall = work + "/rec-install"
        fakeTree(recInstall + ".swap", mark: "v1")
        _ = try? Vendor.installTree(service: source + "/" + Vendor.serviceName, bin: source + "/bin", recInstall, log)
        let recInstallFail = work + "/rec-install-fail"
        fakeTree(recInstallFail + ".swap", mark: "v1")
        _ = died { try Vendor.installTree(service: work + "/no-such.app", bin: source + "/bin", recInstallFail, log) }
        let recRestore = work + "/rec-restore"
        fakeTree(recRestore + ".swap", mark: "v1")
        fakeTree(recRestore + ".previous", mark: "v0")
        let recRestoreOK = try? Vendor.restorePrevious(recRestore, log)
        let recRestoreSolo = work + "/rec-restore-solo"
        fakeTree(recRestoreSolo + ".swap", mark: "v1")
        let recRestoreSoloOK = try? Vendor.restorePrevious(recRestoreSolo, log)
        let recPrevOld = work + "/rec-prev-old"
        fakeTree(recPrevOld, mark: "v2")
        fakeTree(recPrevOld + ".previous.old", mark: "v0")
        let recPrevOldOK = try? Vendor.restorePrevious(recPrevOld, log)
        let recHalfSwap = work + "/rec-half-swap"
        fakeTree(recHalfSwap + ".swap", mark: "half", node: false)
        let recHalfSwapOK = try? Vendor.restorePrevious(recHalfSwap, log)
        let recOccupied = work + "/rec-occupied"
        fakeTree(recOccupied, mark: "v2")
        fakeTree(recOccupied + ".swap", mark: "v1")
        _ = try? Vendor.installTree(service: source + "/" + Vendor.serviceName, bin: source + "/bin", recOccupied, log)
        check("interrupted .swap and .previous.old are recovered when their home is empty and complete, else removed",
              mark(recInstall + ".previous") == "v1" && !files.fileExists(atPath: recInstall + ".swap")
                && mark(recInstallFail) == "v1" && !files.fileExists(atPath: recInstallFail + ".swap")
                && recRestoreOK == true && mark(recRestore) == "v0" && mark(recRestore + ".previous") == "v1"
                && recRestoreSoloOK == false && mark(recRestoreSolo) == "v1"
                && recPrevOldOK == true && mark(recPrevOld) == "v0" && mark(recPrevOld + ".previous") == "v2"
                && !files.fileExists(atPath: recPrevOld + ".previous.old")
                && recHalfSwapOK == false && !files.fileExists(atPath: recHalfSwap)
                && !files.fileExists(atPath: recHalfSwap + ".swap")
                && mark(recOccupied + ".previous") == "v2" && !files.fileExists(atPath: recOccupied + ".swap"))

        // System tools are invoked by absolute path, never through PATH.
        check("codesign, unzip and ditto are invoked by absolute path",
              Vendor.codesign == "/usr/bin/codesign" && Vendor.unzip == "/usr/bin/unzip" && Vendor.ditto == "/usr/bin/ditto")
        let poison = work + "/poison-bin", sentinel = work + "/poison-hit"
        for tool in ["codesign", "unzip", "ditto"] {
            put(poison + "/" + tool, "#!/bin/sh\necho \(tool) >> '\(sentinel)'\nexit 0\n", mode: 0o755)
        }
        let savedPath = Config.environment["PATH"]
        setenv("PATH", poison + ":" + (savedPath ?? "/usr/bin:/bin"), 1)
        _ = Vendor.verifyTree(tree, log)
        _ = died { try Vendor.installTree(service: source + "/" + Vendor.serviceName, bin: source + "/bin", work + "/path-copy", log) }
        _ = died { _ = try Vendor.extractFromZip(work + "/no-such.zip", work + "/path-unzip", log) }
        if let savedPath { setenv("PATH", savedPath, 1) } else { unsetenv("PATH") }
        check("poisoning PATH cannot intercept codesign, unzip or ditto",
              !files.fileExists(atPath: sentinel) && Vendor.isCompleteTree(work + "/path-copy"))

        said = []
        let unsigned = Vendor.verifyTree(tree, log)
        check("a tree whose pieces carry no signature fails, piece by piece",
              !unsigned.ok && unsigned.errors.count == 4 && unsigned.components.isEmpty && said.isEmpty
                && unsigned.errors[0].hasPrefix("Codex Computer Use.app: signature check failed: ")
                && unsigned.errors[1].hasPrefix("SkyComputerUseService: signature check failed: ")
                && unsigned.errors[2].hasPrefix("bin/node_repl: signature check failed: ")
                && unsigned.errors[3].hasPrefix("bin/node: signature check failed: "), unsigned.errors.joined(separator: " | "))
        try? files.removeItem(atPath: tree + "/bin/node")
        chmod(tree + "/bin/node_repl", 0o644)
        let lacking = Vendor.verifyTree(tree, log).errors
        check("a piece that is missing is named, and so is a node_repl that cannot be run",
              lacking.count == 5 && lacking[3] == "bin/node: missing at \(tree)/bin/node"
                && lacking[4] == "bin/node_repl is not executable", lacking.joined(separator: " | "))
        // Signed, but not by OpenAI: an ad-hoc signature has no team at all.
        put(tree + "/bin/node", "#!/bin/sh\necho node\n", mode: 0o755)
        if Shell.run([Vendor.codesign, "-s", "-", "-i", "node", tree + "/bin/node"], timeout: 60)?.status == 0 {
            var errors: [String] = []
            let foreign = Vendor.verifyComponent(tree + "/bin/node", "bin/node", &errors, log)
            check("a piece with a valid signature that is not OpenAI's team's is refused",
                  foreign == nil && errors == ["bin/node: TeamIdentifier is 'not set', expected '2DC432GLL2'"]
                    && Vendor.codesignDetails(tree + "/bin/node").identifier == "node", errors.joined())
        } else {
            Terminal.out("SKIP a piece signed by somebody else: codesign cannot sign here")
        }

        var release = Vendor.Release()
        release.version = verifiedVersion
        release.date = "Fri, 20 Nov 2026 18:22:11 +0000"
        var report = Vendor.Verification()
        report.components = ["bin/node": ["identifier": "node", "team": Vendor.expectedTeamID]]
        let record = Vendor.provenanceRecord(
            origin: ["kind": "archive", "path": "/tmp/a.zip", "url": "https://example.invalid/a.zip"],
            app: ["bundle_id": Config.codexBundleID, "version": verifiedVersion, "build": "30866"], release: release,
            signature: ["checked": true, "ok": true, "pubkey": Vendor.sparklePublicKey, "ed_signature": "c2ln"], report: report)
        said = []
        let written = try? Vendor.writeProvenance(tree, record, log)
        let text = Files.text(tree + "/provenance.json") ?? ""
        check("where a tree came from is written beside it, the way json.dump writes it",
              written == tree + "/provenance.json" && said == ["wrote \(tree)/provenance.json"]
                && text.hasPrefix("{\n  \"app\": {\n    \"build\": \"30866\",\n    \"bundle_id\": \"com.openai.codex\",\n")
                && text.contains("\n  \"expected_team_id\": \"2DC432GLL2\",\n  \"feed\": {\n    \"release_date\": "
                    + "\"Fri, 20 Nov 2026 18:22:11 +0000\",\n    \"url\": \"\(Vendor.feedURL)\",\n    \"verified_pin\": false,\n"
                    + "    \"version\": \"26.1120.50957\"\n  },\n  \"fetched_at\": \"20")
                && text.hasSuffix("\n  \"tool\": \"codex-computer-use\",\n  \"tool_version\": \"\(Config.version)\"\n}\n")
                && !text.contains("tools/fetch-vendor.py"), text)
        let read = Vendor.provenance(of: tree) ?? [:]
        check("and read back; whether its build is verified is today's list's word, not the record's",
              read["version"] as? String == verifiedVersion && read["verified"] as? Bool == true
                && read["released"] as? String == release.date && read["origin"] as? String == "archive"
                && read["signatureChecked"] as? Bool == true && ((read["fetchedAt"] as? String) ?? "").hasSuffix("Z")
                && read.count == 6, JSON.dumps(read))
        put(tree + "/provenance.json", "{\"feed\": {\"version\": \"0.0.1\", \"verified_pin\": true}}")
        let unknown = Vendor.provenance(of: tree) ?? [:]
        put(work + "/odd/provenance.json", "[1, 2]")
        put(work + "/odder/provenance.json", "{\"feed\": \"none\"}")
        check("a record that is not one, or a tree without any, has no provenance",
              unknown["verified"] as? Bool == false && unknown["signatureChecked"] as? Bool == false
                && unknown["origin"] is NSNull && Vendor.provenance(of: work + "/odd") == nil
                && Vendor.provenance(of: work + "/odder") == nil && Vendor.provenance(of: work + "/nothing") == nil)
    }

    // MARK: the commands

    private static func vendorCommands(_ root: String) {
        let files = FileManager.default
        let home = Config.vendorHomeTree, entry = shellQuoted(Config.entry)
        var said: [String] = [], retired = 0
        let log: Vendor.Log = { said.append($0) }
        Vendor.retire = { _ in retired += 1 }
        defer { Vendor.retire = { _ in } }

        let hint = "No runtime is installed.\n"
            + "  Download one from OpenAI's distribution feed:\n    \(entry) --fetch-vendor\n"
            + "  or copy it from an installed Codex app:\n    \(entry) --install-vendor"
        check("with no runtime, what to run to get one is said in full, and said one way",
              Guard.fetchVendorHint() == hint && Guard.noRuntimeHint() == hint
                && !hint.contains("fall back to Codex")
                && Guard.runtimeMissing() == "codex-computer-use: the runtime (the signed `node_repl`) is not installed.\n"
                    + "  Download it:               \(entry) --fetch-vendor\n"
                    + "  or copy it from Codex.app: \(entry) --install-vendor", Guard.fetchVendorHint())
        check("--vendor shows where a runtime is looked for and that none is there",
              CommandLineTool.vendorTable() == "resolved: (none)\n\nuse    service  node_repl  node   path\n"
                + "       no       no         no     \(home)\n\n" + hint, CommandLineTool.vendorTable())
        check("without a source, what is missing is named piece by piece",
              Guard.missingPieces(nil, nil) == ["service bundle", "node_repl", "node"]
                && Guard.missingPieces("", root + "/nowhere") == ["service bundle", "node_repl", "node"])

        // A Codex app to copy from: found before any that is really installed.
        let codex = root + "/installed/ChatGPT.app", bin = codex + "/" + Vendor.cuaRel + "/bin"
        fakeCodexApp(codex)
        let source = Guard.installSource(Vendor.destination(home))
        check("a copy comes from the Codex app when there is no other tree",
              source.origin == "the installed Codex app" && source.service == codex + "/" + Vendor.serviceRel
                && source.bin == bin && Guard.installOrigin(home) == "the installed Codex app"
                && Guard.missingPieces(source.service, source.bin).isEmpty, JSON.dumps([source.service, source.bin]))

        let (copied, detail) = Guard.installVendor(nil, log)
        check("a first copy whose signatures do not hold is refused and leaves nothing at the destination",
              !copied && detail.hasPrefix("staged copy for \(home) failed verification: Codex Computer Use.app: "
                + "signature check failed: ") && detail.contains("; bin/node: signature check failed: ")
                && !files.fileExists(atPath: home) && !files.fileExists(atPath: home + ".staging")
                && !files.fileExists(atPath: home + ".previous") && Config.vendorDir() == nil
                && said.prefix(4) == ["installing from the installed Codex app", "copied Codex Computer Use.app",
                                      "copied bin/node_repl", "copied bin/node"], detail)
        // Follow-up B: an app-only tree (no bin/node_repl or bin/node) is not treated as an installed runtime.
        fakeService(home + "/" + Vendor.serviceName)
        let appOnlyTable = CommandLineTool.vendorTable()
        let appOnlyReport = Vendor.manageReport()
        let appOnlyOrigin = Guard.installOrigin(root + "/elsewhere")
        try? files.removeItem(atPath: home)
        check("an incomplete (app-only) runtime tree is not resolved as installed",
              Config.vendorDir() == nil && appOnlyTable.hasPrefix("resolved: (none)\n")
                && appOnlyTable.contains("--fetch-vendor") && appOnlyReport["inUse"] is NSNull
                && appOnlyOrigin == "the installed Codex app", appOnlyTable)
        fakeTree(home, mark: "in use")
        fakeTree(home + ".previous", mark: "kept good")
        let (again, held) = Guard.installVendor(home, log)
        check("a runtime that is there is not copied over unless told to",
              !again && held == "\(home)/Codex Computer Use.app already exists; pass --force to replace it"
                && mark(home) == "in use" && mark(home + ".previous") == "kept good", held)
        said = []
        let (forced, why) = Guard.installVendor(home, log, force: true)
        check("a forced copy that fails verification leaves both the runtime in use and .previous untouched",
              !forced && why.hasPrefix("staged copy for \(home) failed verification: ") && mark(home) == "in use"
                && mark(home + ".previous") == "kept good" && !files.fileExists(atPath: home + ".staging")
                && said.first == "installing from the installed Codex app"
                && !said.contains("kept the replaced runtime as \(home).previous")
                && !said.contains("restored \(home)"),
              said.joined(separator: " | "))
        check("--vendor then shows it in use",
              CommandLineTool.vendorTable() == "resolved: \(home)\n\nuse    service  node_repl  node   path\n"
                + "<-     yes      yes        yes    \(home)", CommandLineTool.vendorTable())

        let elsewhere = root + "/elsewhere"
        said = []
        let (_, other) = Guard.installVendor(elsewhere, log)
        check("a copy to another place comes from the tree in use, and leaves nothing when verification fails",
              said.first == "installing from \(home)" && other.hasPrefix("staged copy for \(elsewhere) failed verification: ")
                && !files.fileExists(atPath: elsewhere) && !files.fileExists(atPath: elsewhere + ".staging")
                && Guard.installOrigin(elsewhere) == home, said.joined(separator: " | "))
        let (restored, nothing) = Guard.restoreVendor(root + "/nowhere", log)
        said = []
        let (swapped, swap) = Guard.restoreVendor(home, log)
        check("restore verifies .previous before swapping and leaves the runtime in use untouched on failure",
              !restored && nothing == "no previous runtime is kept at \(root)/nowhere.previous" && !swapped
                && swap.hasPrefix("previous runtime at \(home).previous failed verification: ")
                && mark(home) == "in use" && mark(home + ".previous") == "kept good" && said.isEmpty, swap)
        // An incomplete .previous is treated as none by both restore and manageReport.
        try? files.removeItem(atPath: home + ".previous/bin/node")
        let (halfRestored, halfWhy) = Guard.restoreVendor(home, log)
        check("an incomplete .previous is ignored by restore and by --manage vendor",
              !halfRestored && halfWhy == "no previous runtime is kept at \(home).previous"
                && Vendor.manageReport()["previous"] is NSNull)
        fakeTree(home + ".previous", mark: "kept good")
        check("none of this stopped anything: no copy passed its check", retired == 0)

        Vendor.runtimeReplaced(elsewhere, log)
        let untouched = retired
        Vendor.runtimeReplaced(home, log)
        try? files.createSymbolicLink(atPath: root + "/tree-link", withDestinationPath: home)
        Vendor.runtimeReplaced(root + "/tree-link", log)
        Vendor.runtimeReplaced(root + "/no-such-tree", log)
        check("what runs the old runtime is stopped when the tree in use was replaced, however it is named, and only then",
              untouched == 0 && retired == 2, "\(untouched) then \(retired)")

        put(home + "/provenance.json", "{\"feed\": {\"version\": \"\(verifiedVersion)\"}, \"origin\": {\"kind\": \"archive\"}}")
        let report = Vendor.manageReport()
        let service = report["service"] as? [String: Any] ?? [:], previous = report["previous"] as? [String: Any] ?? [:]
        check("the management app is told what is in use, what is kept and what a copy would come from",
              report["inUse"] as? String == home && report["home"] as? String == home
                && service["path"] as? String == home + "/" + Vendor.serviceName && service["version"] as? String == "1.2.3"
                && service["name"] as? String == "Codex Computer Use" && service["build"] as? String == "7"
                && (report["provenance"] as? [String: Any])?["verified"] as? Bool == true
                && previous["path"] as? String == home + ".previous" && previous["provenance"] is NSNull
                && previous["version"] as? String == "1.2.3" && report["copySource"] as? String == "the installed Codex app"
                && report["verified"] as? [String] == [verifiedVersion, "26.924.22138"]
                && (report["candidates"] as? [[String: Any]])?.first?["usable"] as? Bool == true
                && report["arch"] as? String == Vendor.feedArch() && report["feed"] as? String == Vendor.feedURL
                && report.count == 10, JSON.dumps(report))

        Vendor.fetchBytes = { _, _ in fixtureFeed() }
        let offered = (try? Vendor.manageFeed()) ?? [:]
        let builds = offered["releases"] as? [[String: Any]] ?? []
        let mine = ((try? Vendor.parseAppcast(fixtureFeed())) ?? []).filter { Vendor.archMatches($0, Vendor.feedArch()) }
        let known = builds.first { $0["build"] as? String == "30866" }
        check("and what the feed offers this Mac, build by build",
              offered["feed"] as? String == Vendor.feedURL && offered["arch"] as? String == Vendor.feedArch()
                && builds.map { ($0["build"] as? String) ?? "" } == mine.map(\.build)
                && builds.allSatisfy { $0.count == 7 }
                && (known == nil || (known?["published"] as? Int == 1_795_198_931 && known?["verified"] as? Bool == true
                    && known?["signed"] as? Bool == true && known?["bytes"] as? Int == 662_700_032
                    && known?["minimumSystem"] as? String == "14.0"))
                && (builds.first { $0["build"] as? String == "1" }.map { $0["published"] is NSNull && $0["signed"] as? Bool == false } ?? true),
              JSON.dumps(offered))
        Vendor.fetchBytes = { _, _ in throw EngineError.runtime("the network is down") }
        let unread = died { _ = try Vendor.manageFeed() }
        Vendor.fetchBytes = { _, _ in throw EngineError.runtime("no feed is read from a test") }
        check("or why it cannot be read", unread == "could not read \(Vendor.feedURL): the network is down", unread ?? "")

        func parsed(_ arguments: [String]) -> (CommandLineTool.Options, String?) {
            var options = CommandLineTool.Options()
            let problem = CommandLineTool.parse(arguments, into: &options)
            return (options, problem)
        }
        let plain = parsed(["--fetch-vendor"]).0, full = parsed(["--fetch-vendor", "latest", "--force", "--dry-run"]).0
        let flagged = parsed(["--fetch-vendor", "--force"]).0, attached = parsed(["--fetch-vendor=26.1.2"]).0
        check("--fetch-vendor takes a version, 'latest', or nothing for the verified build",
              plain.fetchVendor == "verified" && plain.flags.isEmpty && full.fetchVendor == "latest"
                && full.flags == ["--force", "--dry-run"] && flagged.fetchVendor == "verified" && flagged.flags == ["--force"]
                && attached.fetchVendor == "26.1.2" && parsed(["--fetch-vendor", "-5"]).0.fetchVendor == "-5")
        check("--install-vendor and --restore-vendor take a folder, or mean the runtime's own",
              parsed(["--install-vendor"]).0.installVendor == home && parsed(["--install-vendor", "/a b"]).0.installVendor == "/a b"
                && parsed(["--restore-vendor=/t"]).0.restoreVendor == "/t" && parsed(["--restore-vendor", "--vendor"]).0.restoreVendor == home
                && parsed(["--restore-vendor", "--vendor"]).0.flags == ["--vendor"]
                && parsed(["--vendor-list"]).0.flags == ["--vendor-list"] && parsed(["--force=1"]).1 == "--force takes no value")
        check("without one of the runtime's commands nothing of the runtime's runs",
              (try? CommandLineTool.runtimeCommand(parsed(["--force", "--dry-run"]).0)) == nil
                && (try? CommandLineTool.runtimeCommand(parsed(["--install-vendor="]).0)) == nil)

        // The shared library entry points used by both `cua` and CUA Console.
        retired = 0
        said = []
        Vendor.fetchBytes = { _, _ in fixtureFeed() }
        let dry = Vendor.fetch(verifiedVersion, dryRun: true) { said.append($0) }
        let dryPlan = JSON.object(dry.detail) ?? [:]
        check("Vendor.fetch dry-run returns the plan without retiring anything",
              dry.ok && dryPlan["action"] as? String == "dry-run" && dryPlan["version"] as? String == verifiedVersion
                && retired == 0 && said.first == "reading \(Vendor.feedURL)", dry.detail)
        said = []
        let badFetch = Vendor.fetch("0.0.0-missing") { said.append($0) }
        Vendor.fetchBytes = { _, _ in throw EngineError.runtime("no feed is read from a test") }
        check("Vendor.fetch returns (false, detail) on failure and logs progress",
              !badFetch.ok && badFetch.detail.hasPrefix("fetch-vendor: version '0.0.0-missing' is not in the feed.")
                && retired == 0 && said == ["reading \(Vendor.feedURL)"], badFetch.detail)
        let badInstall = Vendor.install(home, force: false) { said.append($0) }
        let badRestore = Vendor.restore(root + "/nowhere") { said.append($0) }
        check("Vendor.install and Vendor.restore return (false, detail) and do not retire on failure",
              !badInstall.ok && badInstall.detail.contains("already exists") && !badRestore.ok
                && badRestore.detail.contains("no previous runtime") && retired == 0,
              "\(badInstall.detail) | \(badRestore.detail)")
        let formatted = Manage.json(["b": 1, "a": 2], status: 0)
        let compact = Manage.json(["ok": false, "error": "x"], status: 1)
        check("Manage.json formats status 0 indented and failures compact",
              formatted == "{\n  \"a\": 2,\n  \"b\": 1\n}" && compact == #"{"error": "x", "ok": false}"#,
              "\(formatted) | \(compact)")
    }
}
