import Foundation

/// `--http`, `--install-http`, `--remove-http` and `--http-status` in `cua --selftest`:
/// the 17-rule request validator, the bearer token file, the LaunchAgent plist and
/// seams, the refusal audit throttle, and the shared MCP dispatcher. Pure and local:
/// no socket, no `launchctl`, no real HOME.
extension SelfTest {
    static func http(_ scratch: String) {
        httpDecision()
        httpRuleOrder()
        httpToken(scratch)
        httpAgentAndStatus(scratch)
        httpRefusalThrottle(scratch)
        httpSharedDispatch()
        httpServerQueueAndIdle(scratch)
        httpCommandLine()
        httpPlace(scratch)
    }

    private static let samplePort = 47_318
    private static let sampleTokenHex = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
    private static var sampleTokenBytes: [UInt8] { Array(sampleTokenHex.utf8) }

    private static func makeRawRequest(
        method: String = "POST",
        target: String = "/mcp",
        version: String = "HTTP/1.1",
        headers: [(String, String)]? = nil,
        body: Data = Data(#"{"jsonrpc":"2.0","id":1,"method":"ping"}"#.utf8),
        lineEnding: String = "\r\n",
        emptyLineEnding: String? = nil
    ) -> Data {
        let usedHeaders = headers ?? [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("Authorization", "Bearer \(sampleTokenHex)"),
            ("Content-Length", "\(body.count)"),
            ("Content-Type", "application/json"),
        ]
        var head = "\(method) \(target) \(version)\(lineEnding)"
        for (name, value) in usedHeaders {
            head += "\(name): \(value)\(lineEnding)"
        }
        head += emptyLineEnding ?? lineEnding
        var raw = Data(head.utf8)
        raw.append(body)
        return raw
    }

    private static func refused(_ raw: Data, port: Int = samplePort) -> (HTTP.Answer, String)? {
        if case .refused(let answer, let why) = HTTP.decide(raw, port: port, token: sampleTokenBytes) {
            return (answer, why)
        }
        return nil
    }

    private static func checkCommonHeaders(_ answer: HTTP.Answer) -> Bool {
        let map = answer.headerMap
        let hasCORS = answer.headers.contains { $0.0.lowercased().hasPrefix("access-control-") }
        let contentTypeOK = answer.body.isEmpty
            ? map["Content-Type"] == nil
            : map["Content-Type"] == "application/json"
        return !hasCORS
            && map["Connection"] == "close"
            && map["Cache-Control"] == "no-store"
            && map["X-Content-Type-Options"] == "nosniff"
            && map["Content-Length"] == "\(answer.body.utf8.count)"
            && contentTypeOK
    }

    // MARK: 1. every row of the 17-rule table on both sides of its limit

    private static func httpDecision() {
        let validBody = Data(#"{"jsonrpc":"2.0","id":1,"method":"ping"}"#.utf8)

        // Row 1: head <= 16,384 bytes and <= 64 header lines -> pass; > -> 431.
        let baseHead = "POST /mcp HTTP/1.1\r\n"
            + "Host: 127.0.0.1:\(samplePort)\r\n"
            + "Authorization: Bearer \(sampleTokenHex)\r\n"
            + "Content-Length: \(validBody.count)\r\n"
            + "Content-Type: application/json\r\n"
        let padHeaderPrefix = "X-Pad: "
        let exact16384ValueCount = HTTP.maxHeadBytes - baseHead.utf8.count - padHeaderPrefix.utf8.count - 4
        let exact16384Head = Data((baseHead + padHeaderPrefix
            + String(repeating: "a", count: exact16384ValueCount) + "\r\n\r\n").utf8) + validBody
        let over16385Head = Data((baseHead + padHeaderPrefix
            + String(repeating: "a", count: exact16384ValueCount + 1) + "\r\n\r\n").utf8) + validBody
        let over16385Unterminated = Data(repeating: 0x41, count: HTTP.maxHeadBytes + 1)
        check("rule 1: a 16,384-byte head passes and a 16,385-byte head gets 431",
              refused(exact16384Head) == nil
                && refused(over16385Head)?.0.status == 431
                && refused(over16385Unterminated)?.0.status == 431)

        var headers64: [(String, String)] = [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("Authorization", "Bearer \(sampleTokenHex)"),
            ("Content-Length", "\(validBody.count)"),
            ("Content-Type", "application/json"),
        ]
        while headers64.count < 64 { headers64.append(("X-H\(headers64.count)", "1")) }
        let headers65 = headers64 + [("X-Extra", "1")]
        check("rule 1: 64 header lines pass and 65 header lines get 431",
              refused(makeRawRequest(headers: headers64)) == nil
                && refused(makeRawRequest(headers: headers65))?.0.status == 431)

        // Row 2: request line syntax, method 1-16 uppercase, target 1-2048 visible ASCII, CRLF, CTLs, HTTP/d.d -> 505.
        let method1 = makeRawRequest(method: "A")       // passes rule 2, fails rule 9 with 405
        let method16 = makeRawRequest(method: String(repeating: "A", count: 16))
        let method17 = makeRawRequest(method: String(repeating: "A", count: 17))
        let methodLower = makeRawRequest(method: "post")
        let methodDigit = makeRawRequest(method: "POST2")
        let methodEmpty = makeRawRequest(method: "")
        check("rule 2: method of 1..16 uppercase ASCII letters passes rule 2; 0, 17, lowercase or digits get 400",
              refused(method1)?.0.status == 405
                && refused(method16)?.0.status == 405
                && refused(method17)?.0.status == 400
                && refused(methodLower)?.0.status == 400
                && refused(methodDigit)?.0.status == 400
                && refused(methodEmpty)?.0.status == 400)

        let target1 = makeRawRequest(target: "/")       // passes rule 2, fails rule 8 with 404
        let target2048 = makeRawRequest(target: "/" + String(repeating: "a", count: 2047))
        let target2049 = makeRawRequest(target: "/" + String(repeating: "a", count: 2048))
        let targetEmpty = makeRawRequest(target: "")
        let targetSpace = makeRawRequest(target: "/mcp extra")
        let targetNonASCII = makeRawRequest(target: "/café")
        check("rule 2: target of 1..2,048 visible ASCII chars passes rule 2; 0, 2,049, space or non-ASCII get 400",
              refused(target1)?.0.status == 404
                && refused(target2048)?.0.status == 404
                && refused(target2049)?.0.status == 400
                && refused(targetEmpty)?.0.status == 400
                && refused(targetSpace)?.0.status == 400
                && refused(targetNonASCII)?.0.status == 400)

        let bareLFHead = makeRawRequest(lineEnding: "\n")
        let bareLFEmpty = makeRawRequest(emptyLineEnding: "\n")
        let bareCRInLine = makeRawRequest(headers: [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("X-Bad", "a\rb"),
            ("Authorization", "Bearer \(sampleTokenHex)"),
            ("Content-Length", "\(validBody.count)"),
            ("Content-Type", "application/json"),
        ])
        let nulInHeader = makeRawRequest(headers: [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("X-Bad", "a\u{00}b"),
            ("Authorization", "Bearer \(sampleTokenHex)"),
            ("Content-Length", "\(validBody.count)"),
            ("Content-Type", "application/json"),
        ])
        let delInHeader = makeRawRequest(headers: [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("X-Bad", "a\u{7F}b"),
            ("Authorization", "Bearer \(sampleTokenHex)"),
            ("Content-Length", "\(validBody.count)"),
            ("Content-Type", "application/json"),
        ])
        let tabInValue = makeRawRequest(headers: [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("X-Tab", "left\tright"),
            ("Authorization", "Bearer \(sampleTokenHex)"),
            ("Content-Length", "\(validBody.count)"),
            ("Content-Type", "application/json"),
        ])
        let tabInRequestLine = Data("POST\t/mcp HTTP/1.1\r\nHost: 127.0.0.1:\(samplePort)\r\n\r\n".utf8)
        let unterminatedHead = Data("POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:\(samplePort)\r\n".utf8)
        check("rule 2: bare LF, bare CR, NUL, DEL, HT in request line and unterminated heads get 400; HT in header value passes",
              refused(bareLFHead)?.0.status == 400
                && refused(bareLFEmpty)?.0.status == 400
                && refused(bareCRInLine)?.0.status == 400
                && refused(nulInHeader)?.0.status == 400
                && refused(delInHeader)?.0.status == 400
                && refused(tabInRequestLine)?.0.status == 400
                && refused(unterminatedHead)?.0.status == 400
                && refused(tabInValue) == nil)

        let http10 = makeRawRequest(version: "HTTP/1.0")
        let http20 = makeRawRequest(version: "HTTP/2.0")
        let http09 = makeRawRequest(version: "HTTP/0.9")
        let httpBadVer1 = makeRawRequest(version: "HTTP/1")
        let httpBadVer2 = makeRawRequest(version: "http/1.1")
        let httpBadVer3 = makeRawRequest(version: "HTTP/1.10")
        let http10BadMethod = makeRawRequest(method: "post", version: "HTTP/1.0")
        check("rule 2: HTTP/1.1 passes; other well-formed HTTP/d.d versions get 505; malformed versions or lines get 400",
              refused(http10)?.0.status == 505
                && refused(http20)?.0.status == 505
                && refused(http09)?.0.status == 505
                && refused(httpBadVer1)?.0.status == 400
                && refused(httpBadVer2)?.0.status == 400
                && refused(httpBadVer3)?.0.status == 400
                && refused(http10BadMethod)?.0.status == 400)

        // Row 3: RFC 9110 token header names, colon directly after, OWS around value, no folding.
        let tokenNameValid = makeRawRequest(headers: [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("!#$%&'*+-.^_`|~09AZaz", "\t value \t"),
            ("X-Empty", ""),
            ("Authorization", "Bearer \(sampleTokenHex)"),
            ("Content-Length", "\(validBody.count)"),
            ("Content-Type", "application/json"),
        ])
        let spaceBeforeColon = Data(("POST /mcp HTTP/1.1\r\nHost : 127.0.0.1:\(samplePort)\r\n\r\n").utf8)
        let emptyHeaderName = Data(("POST /mcp HTTP/1.1\r\n: value\r\nHost: 127.0.0.1:\(samplePort)\r\n\r\n").utf8)
        let missingColon = Data(("POST /mcp HTTP/1.1\r\nNoColonHere\r\nHost: 127.0.0.1:\(samplePort)\r\n\r\n").utf8)
        let spaceFolded = Data(("POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:\(samplePort)\r\n folded: 1\r\n\r\n").utf8)
        let tabFolded = Data(("POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:\(samplePort)\r\n\tfolded: 1\r\n\r\n").utf8)
        let delimiterInName = makeRawRequest(headers: [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("X(Bad)", "1"),
            ("Authorization", "Bearer \(sampleTokenHex)"),
            ("Content-Length", "\(validBody.count)"),
            ("Content-Type", "application/json"),
        ])
        check("rule 3: RFC 9110 token names and OWS pass; space before colon, folding, missing colon or delimiters get 400",
              refused(tokenNameValid) == nil
                && refused(spaceBeforeColon)?.0.status == 400
                && refused(emptyHeaderName)?.0.status == 400
                && refused(missingColon)?.0.status == 400
                && refused(spaceFolded)?.0.status == 400
                && refused(tabFolded)?.0.status == 400
                && refused(delimiterInName)?.0.status == 400)

        // Row 4: Host appears once -> pass; 0 or 2 -> 400.
        let noHost = makeRawRequest(headers: [
            ("Authorization", "Bearer \(sampleTokenHex)"),
            ("Content-Length", "\(validBody.count)"),
            ("Content-Type", "application/json"),
        ])
        let twoHosts = makeRawRequest(headers: [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("host", "127.0.0.1:\(samplePort)"),
            ("Authorization", "Bearer \(sampleTokenHex)"),
            ("Content-Length", "\(validBody.count)"),
            ("Content-Type", "application/json"),
        ])
        check("rule 4: one Host passes; missing or duplicate Host (even equal) gets 400",
              refused(noHost)?.0.status == 400 && refused(twoHosts)?.0.status == 400)

        // Row 5: Host value 127.0.0.1:<port> -> pass; anything else, localhost included, 403.
        func withHost(_ host: String) -> Data {
            makeRawRequest(headers: [
                ("hOsT", host),
                ("Authorization", "Bearer \(sampleTokenHex)"),
                ("Content-Length", "\(validBody.count)"),
                ("Content-Type", "application/json"),
            ])
        }
        check("rule 5: 127.0.0.1:<port> passes; localhost, a wrong port, a leading zero or another host gets 403",
              refused(withHost("127.0.0.1:\(samplePort)")) == nil
                && refused(withHost("localhost:\(samplePort)"))?.0.status == 403
                && refused(withHost("LoCaLhOsT:\(samplePort)"))?.0.status == 403
                && refused(withHost("127.0.0.1"))?.0.status == 403
                && refused(withHost("localhost"))?.0.status == 403
                && refused(withHost("127.0.0.1:\(samplePort + 1)"))?.0.status == 403
                && refused(withHost("127.0.0.1:0\(samplePort)"))?.0.status == 403
                && refused(withHost("[::1]:\(samplePort)"))?.0.status == 403
                && refused(withHost("0.0.0.0:\(samplePort)"))?.0.status == 403
                && refused(withHost("evil.example:\(samplePort)"))?.0.status == 403
                && refused(withHost(""))?.0.status == 403)

        // Row 6: no Origin -> pass; any Origin (empty, null, self, foreign) -> 403.
        for origin in ["", "null", "http://127.0.0.1:\(samplePort)", "https://evil.example"] {
            let req = makeRawRequest(headers: [
                ("Host", "127.0.0.1:\(samplePort)"),
                ("oRiGiN", origin),
                ("Authorization", "Bearer \(sampleTokenHex)"),
                ("Content-Length", "\(validBody.count)"),
                ("Content-Type", "application/json"),
            ])
            check("rule 6: Origin '\(origin.isEmpty ? "<empty>" : origin)' is refused with 403",
                  refused(req)?.0.status == 403)
        }

        // Row 7: Authorization once, Bearer (any case) + single SP + exact 64 lowercase hex token -> pass; else 401 + WWW-Authenticate: Bearer.
        let bearerMixedCase = makeRawRequest(headers: [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("aUtHoRiZaTiOn", "bEaReR \(sampleTokenHex)"),
            ("Content-Length", "\(validBody.count)"),
            ("Content-Type", "application/json"),
        ])
        let missingAuth = makeRawRequest(headers: [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("Content-Length", "\(validBody.count)"),
            ("Content-Type", "application/json"),
        ])
        let dupAuth = makeRawRequest(headers: [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("Authorization", "Bearer \(sampleTokenHex)"),
            ("authorization", "Bearer \(sampleTokenHex)"),
            ("Content-Length", "\(validBody.count)"),
            ("Content-Type", "application/json"),
        ])
        let wrongAuths = [
            "Basic \(sampleTokenHex)",
            "Bearer  \(sampleTokenHex)",
            "Bearer\t\(sampleTokenHex)",
            "Bearer",
            "Bearer " + String(sampleTokenHex.dropLast()),
            "Bearer " + sampleTokenHex + "0",
            "Bearer " + sampleTokenHex.uppercased(),
            "Bearer " + String(repeating: "f", count: 64),
        ]
        check("rule 7: exact Bearer token passes; missing, duplicate or mismatched token gets 401 with WWW-Authenticate: Bearer",
              refused(bearerMixedCase) == nil
                && refused(missingAuth)?.0.status == 401
                && refused(missingAuth)?.0.headerMap["WWW-Authenticate"] == "Bearer"
                && refused(dupAuth)?.0.status == 401
                && wrongAuths.allSatisfy { val in
                    let r = refused(makeRawRequest(headers: [
                        ("Host", "127.0.0.1:\(samplePort)"),
                        ("Authorization", val),
                        ("Content-Length", "\(validBody.count)"),
                        ("Content-Type", "application/json"),
                    ]))
                    return r?.0.status == 401 && r?.0.headerMap["WWW-Authenticate"] == "Bearer"
                })

        // Row 8: target == "/mcp" -> pass; anything else -> 404.
        let badTargets = ["/", "/mcp/", "/mcp?x=1", "/mcp#frag", "/MCP", "//mcp",
                          "/%6dcp", "http://127.0.0.1:\(samplePort)/mcp", "*"]
        check("rule 8: /mcp passes and any other target gets 404",
              badTargets.allSatisfy { refused(makeRawRequest(target: $0))?.0.status == 404 })

        // Row 9: method == "POST" -> pass; GET/DELETE/OPTIONS/PUT/HEAD -> 405 with Allow: POST.
        check("rule 9: POST passes and other methods get 405 with Allow: POST",
              ["GET", "DELETE", "OPTIONS", "PUT", "HEAD"].allSatisfy { m in
                  let r = refused(makeRawRequest(method: m))
                  return r?.0.status == 405 && r?.0.headerMap["Allow"] == "POST"
              })

        // Row 10: no Transfer-Encoding -> pass; any Transfer-Encoding -> 400.
        let withTE = makeRawRequest(headers: [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("Authorization", "Bearer \(sampleTokenHex)"),
            ("Transfer-Encoding", "chunked"),
            ("Content-Length", "\(validBody.count)"),
            ("Content-Type", "application/json"),
        ])
        let withEmptyTE = makeRawRequest(headers: [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("Authorization", "Bearer \(sampleTokenHex)"),
            ("transfer-encoding", ""),
            ("Content-Length", "\(validBody.count)"),
            ("Content-Type", "application/json"),
        ])
        check("rule 10: Transfer-Encoding is refused with 400",
              refused(withTE)?.0.status == 400 && refused(withEmptyTE)?.0.status == 400)

        // Row 11: Content-Length present -> pass; missing -> 411.
        let noCL = makeRawRequest(headers: [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("Authorization", "Bearer \(sampleTokenHex)"),
            ("Content-Type", "application/json"),
        ])
        check("rule 11: missing Content-Length gets 411", refused(noCL)?.0.status == 411)

        // Row 12: Content-Length once and 1-9 ASCII digits -> pass; duplicate, non-digit or 10 digits -> 400.
        let dupCL = makeRawRequest(headers: [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("Authorization", "Bearer \(sampleTokenHex)"),
            ("Content-Length", "\(validBody.count)"),
            ("content-length", "\(validBody.count)"),
            ("Content-Type", "application/json"),
        ])
        let badCLs = ["", "-1", "+2", "12a", "2, 2", "1000000000", "0000000002"]
        check("rule 12: duplicate, non-digit or 10-digit Content-Length gets 400",
              refused(dupCL)?.0.status == 400
                && badCLs.allSatisfy { cl in
                    refused(makeRawRequest(headers: [
                        ("Host", "127.0.0.1:\(samplePort)"),
                        ("Authorization", "Bearer \(sampleTokenHex)"),
                        ("Content-Length", cl),
                        ("Content-Type", "application/json"),
                    ]))?.0.status == 400
                })

        // Row 13: Content-Length <= 8,388,608 passes rule 13 (including a full 8,388,608-byte JSON body);
        // 8,388,609 and 999,999,999 get 413 before body read.
        let full8MBPrefix = #"{"jsonrpc":"2.0","id":1,"method":"ping","pad":""#
        let full8MBSuffix = #"}"#
        let full8MBPadCount = HTTP.maxBodyBytes - full8MBPrefix.utf8.count - full8MBSuffix.utf8.count - 1
        let full8MBBody = Data((full8MBPrefix + String(repeating: "x", count: full8MBPadCount) + "\"" + full8MBSuffix).utf8)
        let full8MBValid = makeRawRequest(body: full8MBBody)
        let over8MB = makeRawRequest(headers: [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("Authorization", "Bearer \(sampleTokenHex)"),
            ("Content-Length", "8388609"),
            ("Content-Type", "application/json"),
        ], body: Data())
        let nineNines = makeRawRequest(headers: [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("Authorization", "Bearer \(sampleTokenHex)"),
            ("Content-Length", "999999999"),
            ("Content-Type", "application/json"),
        ], body: Data())
        var full8MBDispatched = false
        if case .dispatch(_, _, let m, _) = HTTP.decide(full8MBValid, port: samplePort, token: sampleTokenBytes) {
            full8MBDispatched = (m == "ping" && full8MBBody.count == HTTP.maxBodyBytes)
        }
        check("rule 13: a full 8,388,608-byte body passes and 8,388,609 gets 413 without reading the body",
              full8MBDispatched
                && refused(over8MB)?.0.status == 413
                && refused(nineNines)?.0.status == 413)

        // Row 14: Content-Type once and media type application/json (any case, params ignored) -> pass; else 415.
        let ctParams = makeRawRequest(headers: [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("Authorization", "Bearer \(sampleTokenHex)"),
            ("Content-Length", "\(validBody.count)"),
            ("cOnTeNt-TyPe", "Application/JSON ; charset=utf-8; version=1"),
        ])
        let missingCT = makeRawRequest(headers: [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("Authorization", "Bearer \(sampleTokenHex)"),
            ("Content-Length", "\(validBody.count)"),
        ])
        let dupCT = makeRawRequest(headers: [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("Authorization", "Bearer \(sampleTokenHex)"),
            ("Content-Length", "\(validBody.count)"),
            ("Content-Type", "application/json"),
            ("content-type", "application/json"),
        ])
        let badCTs = ["", "text/plain", "text/json", "application/jsonl", "application/problem+json", "application /json"]
        check("rule 14: application/json (with parameters) passes; missing, duplicate or other media types get 415",
              refused(ctParams) == nil
                && refused(missingCT)?.0.status == 415
                && refused(dupCT)?.0.status == 415
                && badCTs.allSatisfy { ct in
                    refused(makeRawRequest(headers: [
                        ("Host", "127.0.0.1:\(samplePort)"),
                        ("Authorization", "Bearer \(sampleTokenHex)"),
                        ("Content-Length", "\(validBody.count)"),
                        ("Content-Type", ct),
                    ]))?.0.status == 415
                })

        // Row 15: exact Content-Length bytes of UTF-8 JSON -> pass (bytes past it ignored); else 400 -32700 Parse error.
        let withTrailingGarbage = makeRawRequest(headers: [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("Authorization", "Bearer \(sampleTokenHex)"),
            ("Content-Length", "\(validBody.count)"),
            ("Content-Type", "application/json"),
        ], body: validBody + Data("TRAILING NON-JSON".utf8) + Data([0xFF]))
        let invalidUTF8 = makeRawRequest(body: Data([0x7B, 0xFF, 0x7D]))
        let bomBody = makeRawRequest(body: Data([0xEF, 0xBB, 0xBF, 0x7B, 0x7D]))
        let brokenJSON = makeRawRequest(body: Data("{not json".utf8))
        let nanJSON = makeRawRequest(body: Data(#"{"id":NaN}"#.utf8))
        let shortBody = makeRawRequest(headers: [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("Authorization", "Bearer \(sampleTokenHex)"),
            ("Content-Length", "50"),
            ("Content-Type", "application/json"),
        ], body: Data("{}".utf8))
        check("rule 15: exact Content-Length UTF-8 JSON passes (ignoring trailing bytes); invalid UTF-8, BOM, NaN or truncated JSON gets -32700",
              refused(withTrailingGarbage) == nil
                && [invalidUTF8, bomBody, brokenJSON, nanJSON, shortBody].allSatisfy { req in
                    let r = refused(req)
                    return r?.0.status == 400 && r?.0.body == HTTP.parseErrorBody
                })

        // Row 16: JSON object passes; batch array or scalar gets 400 -32600 Invalid Request.
        let nonObjects = [
            #"[{"jsonrpc":"2.0","id":1,"method":"ping"}]"#,
            "[]", "\"hello\"", "42", "true", "null",
        ]
        check("rule 16: JSON object passes rule 16; batch arrays and scalars get 400 with -32600 Invalid Request",
              nonObjects.allSatisfy { raw in
                  let r = refused(makeRawRequest(body: Data(raw.utf8)))
                  return r?.0.status == 400 && r?.0.body == HTTP.invalidRequestBody
              })

        // Row 17: MCP-Protocol-Version absent or supported once -> pass; duplicate or unsupported -> 400.
        for proto in MCP.protocols {
            let ok = makeRawRequest(headers: [
                ("Host", "127.0.0.1:\(samplePort)"),
                ("Authorization", "Bearer \(sampleTokenHex)"),
                ("Content-Length", "\(validBody.count)"),
                ("Content-Type", "application/json"),
                ("MCP-Protocol-Version", proto),
            ])
            check("rule 17: MCP-Protocol-Version \(proto) passes", refused(ok) == nil)
        }
        let dupProto = makeRawRequest(headers: [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("Authorization", "Bearer \(sampleTokenHex)"),
            ("Content-Length", "\(validBody.count)"),
            ("Content-Type", "application/json"),
            ("MCP-Protocol-Version", "2025-06-18"),
            ("mcp-protocol-version", "2025-06-18"),
        ])
        let badProto = makeRawRequest(headers: [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("Authorization", "Bearer \(sampleTokenHex)"),
            ("Content-Length", "\(validBody.count)"),
            ("Content-Type", "application/json"),
            ("MCP-Protocol-Version", "1999-01-01"),
        ])
        check("rule 17: duplicate or unsupported MCP-Protocol-Version gets 400 with fixed error body",
              refused(dupProto)?.0.status == 400
                && refused(badProto)?.0.status == 400
                && refused(badProto)?.0.body == #"{"error":"bad request"}"#)

        // Post-table classification: request vs notification (202) vs response (202), Accept ignored, headers verified.
        let withWildAccept = makeRawRequest(headers: [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("Authorization", "Bearer \(sampleTokenHex)"),
            ("Accept", "text/html"),
            ("Content-Length", "\(validBody.count)"),
            ("Content-Type", "application/json"),
        ])
        var dispatchedMethod: String?
        if case .dispatch(_, let id, let method, _) = HTTP.decide(withWildAccept, port: samplePort, token: sampleTokenBytes),
           (id as? NSNumber)?.intValue == 1 {
            dispatchedMethod = method
        }
        let notification = makeRawRequest(body: Data(#"{"jsonrpc":"2.0","method":"notifications/initialized"}"#.utf8))
        let clientResponse = makeRawRequest(body: Data(#"{"jsonrpc":"2.0","id":9,"result":{}}"#.utf8))
        let nonStringMethod = makeRawRequest(body: Data(#"{"jsonrpc":"2.0","id":1,"method":123}"#.utf8))
        var notifAnswer: HTTP.Answer?, respAnswer: HTTP.Answer?
        if case .accepted(let a) = HTTP.decide(notification, port: samplePort, token: sampleTokenBytes) { notifAnswer = a }
        if case .accepted(let a) = HTTP.decide(clientResponse, port: samplePort, token: sampleTokenBytes) { respAnswer = a }
        check("a JSON-RPC request dispatches, notifications and responses get 202 with empty body, and Accept is not checked",
              dispatchedMethod == "ping"
                && notifAnswer?.status == 202 && notifAnswer?.body == "" && notifAnswer.map(checkCommonHeaders) == true
                && respAnswer?.status == 202 && respAnswer?.body == "" && respAnswer.map(checkCommonHeaders) == true
                && refused(nonStringMethod)?.0.body == HTTP.invalidRequestBody)

        // Verify common headers and non-echoing 2-3 word fixed error bodies across every error status.
        let statuses = [400, 401, 403, 404, 405, 411, 413, 415, 431, 503, 505]
        let allHeadersAndBodiesValid = statuses.allSatisfy { code in
            let ans = HTTP.Answer.error(code)
            let words = HTTP.Answer.fixedErrorWords(code).split(separator: " ")
            return checkCommonHeaders(ans) && (2...3).contains(words.count)
                && ans.body == #"{"error":"\#(HTTP.Answer.fixedErrorWords(code))"}"#
        }
        check("every HTTP status uses the required security headers and a fixed 2-3 word error body",
              allHeadersAndBodiesValid)
    }

    // MARK: 2. strict pairwise precedence: row (k-1) beats row k for all k in 2...17

    private static func httpRuleOrder() {
        let validBody = Data(#"{"jsonrpc":"2.0","id":1,"method":"ping"}"#.utf8)

        // 1 beats 2: 65 headers AND HTTP/1.0 -> 431 (not 505).
        let r1vs2 = makeRawRequest(version: "HTTP/1.0", headers: (0..<65).map { ("X-H\($0)", "1") })
        // 2 beats 3: HTTP/1.0 AND folded header -> 505 (not 400).
        let r2vs3 = Data("POST /mcp HTTP/1.0\r\n\tfolded: 1\r\n\r\n".utf8)
        // 3 beats 4: bad header name AND missing Host -> why == "header" (not "host_header").
        let r3vs4 = Data("POST /mcp HTTP/1.1\r\nBad Name: 1\r\n\r\n".utf8)
        // 4 beats 5: duplicate bad Host -> 400 (not 403).
        let r4vs5 = makeRawRequest(headers: [("Host", "evil.example"), ("Host", "evil.example")])
        // 5 beats 6: bad Host AND Origin present -> why == "host" (both 403, reason distinguishes).
        let r5vs6 = makeRawRequest(headers: [("Host", "evil.example"), ("Origin", "https://evil.example")])
        // 6 beats 7: Origin present AND bad token -> 403 (not 401).
        let r6vs7 = makeRawRequest(headers: [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("Origin", "https://evil.example"),
            ("Authorization", "Bearer wrong"),
        ])
        // 7 beats 8: bad token AND wrong path /wrong -> 401 (not 404).
        let r7vs8 = makeRawRequest(target: "/wrong", headers: [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("Authorization", "Bearer wrong"),
        ])
        // 8 beats 9: wrong path /wrong AND GET -> 404 (not 405).
        let r8vs9 = makeRawRequest(method: "GET", target: "/wrong", headers: [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("Authorization", "Bearer \(sampleTokenHex)"),
        ])
        // 9 beats 10: GET /mcp AND Transfer-Encoding -> 405 (not 400).
        let r9vs10 = makeRawRequest(method: "GET", headers: [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("Authorization", "Bearer \(sampleTokenHex)"),
            ("Transfer-Encoding", "chunked"),
        ])
        // 10 beats 11: Transfer-Encoding AND missing Content-Length -> 400 (not 411).
        let r10vs11 = makeRawRequest(headers: [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("Authorization", "Bearer \(sampleTokenHex)"),
            ("Transfer-Encoding", "chunked"),
        ])
        // 11 beats 12/14: missing Content-Length AND missing Content-Type -> 411 (not 415).
        let r11vs12 = makeRawRequest(headers: [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("Authorization", "Bearer \(sampleTokenHex)"),
        ])
        // 12 beats 13: 10-digit Content-Length (1000000000 > 8MB) -> 400 (not 413).
        let r12vs13 = makeRawRequest(headers: [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("Authorization", "Bearer \(sampleTokenHex)"),
            ("Content-Length", "1000000000"),
        ], body: Data())
        // 13 beats 14: Content-Length 8,388,609 AND Content-Type text/plain -> 413 (not 415).
        let r13vs14 = makeRawRequest(headers: [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("Authorization", "Bearer \(sampleTokenHex)"),
            ("Content-Length", "8388609"),
            ("Content-Type", "text/plain"),
        ], body: Data())
        // 14 beats 15: Content-Type text/plain AND invalid JSON -> 415 (not 400 -32700).
        let r14vs15 = makeRawRequest(headers: [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("Authorization", "Bearer \(sampleTokenHex)"),
            ("Content-Length", "5"),
            ("Content-Type", "text/plain"),
        ], body: Data("{bad!".utf8))
        // 15 beats 16: invalid JSON "[bad" -> -32700 Parse error (not -32600 Invalid Request).
        let r15vs16 = makeRawRequest(body: Data("[bad".utf8))
        // 16 beats 17: JSON array "[]" AND unsupported MCP-Protocol-Version -> -32600 Invalid Request (not fixed 400).
        let r16vs17 = makeRawRequest(headers: [
            ("Host", "127.0.0.1:\(samplePort)"),
            ("Authorization", "Bearer \(sampleTokenHex)"),
            ("Content-Length", "2"),
            ("Content-Type", "application/json"),
            ("MCP-Protocol-Version", "1999-01-01"),
        ], body: Data("[]".utf8))
        // Also bad Host + bad token -> 403 (explicitly cited in the brief).
        let hostBeatsToken = makeRawRequest(headers: [
            ("Host", "evil.example:\(samplePort)"),
            ("Authorization", "Bearer wrong"),
            ("Content-Length", "\(validBody.count)"),
            ("Content-Type", "application/json"),
        ])

        check("rules 1..17 are checked strictly in order, each beating the next when both fail",
              refused(r1vs2)?.0.status == 431
                && refused(r2vs3)?.0.status == 505
                && refused(r3vs4)?.1 == "header"
                && refused(r4vs5)?.0.status == 400
                && refused(r5vs6)?.1 == "host"
                && refused(r6vs7)?.0.status == 403
                && refused(r7vs8)?.0.status == 401
                && refused(r8vs9)?.0.status == 404
                && refused(r9vs10)?.0.status == 405
                && refused(r10vs11)?.0.status == 400
                && refused(r11vs12)?.0.status == 411
                && refused(r12vs13)?.0.status == 400
                && refused(r13vs14)?.0.status == 413
                && refused(r14vs15)?.0.status == 415
                && refused(r15vs16)?.0.body == HTTP.parseErrorBody
                && refused(r16vs17)?.0.body == HTTP.invalidRequestBody
                && refused(hostBeatsToken)?.0.status == 403)
    }

    // MARK: 3. token creation, permissions, symlinks, owner, content & constant-time compare

    private static func httpToken(_ scratch: String) {
        let root = scratch + "/http-tokens"
        let files = FileManager.default
        try? files.createDirectory(atPath: root, withIntermediateDirectories: true)

        let dir1 = root + "/s1", dir2 = root + "/s2"
        let tok1 = try? HTTP.loadOrCreateToken(in: dir1)
        let tok2 = try? HTTP.loadOrCreateToken(in: dir2)
        let path1 = dir1 + "/http-token"
        var st = stat()
        let statOK = lstat(path1, &st) == 0
        let mode = Int(st.st_mode & 0o777)
        let rawDisk = Files.read(path1) ?? Data()
        check("a missing http-token is created with 0600, regular file, 64 lowercase hex digits + newline",
              statOK && (st.st_mode & S_IFMT) == S_IFREG && mode == 0o600
                && tok1?.count == 64 && tok2?.count == 64 && tok1 != tok2
                && rawDisk.count == 65 && rawDisk.last == 0x0A
                && tok1?.allSatisfy(HTTP.isLowerHex) == true,
              "mode=\(String(mode, radix: 8)) len=\(rawDisk.count)")

        // Reading again returns the same token without changing it; 64 bytes without trailing newline also valid; 0400 valid.
        let again = try? HTTP.loadOrCreateToken(in: dir1)
        let dirNoNL = root + "/no-nl"
        try? files.createDirectory(atPath: dirNoNL, withIntermediateDirectories: true)
        let noNLPath = dirNoNL + "/http-token"
        _ = files.createFile(atPath: noNLPath, contents: Data(sampleTokenHex.utf8),
                             attributes: [.posixPermissions: 0o400])
        let readNoNL = try? HTTP.loadOrCreateToken(in: dirNoNL)
        chmod(noNLPath, 0o600)
        check("an existing valid token (with or without newline, 0600 or 0400) is kept and read",
              again == tok1 && readNoNL == sampleTokenBytes)

        // Faults: symlink to valid file, dangling symlink, directory, group/other bits, wrong owner, malformed contents.
        func fault(_ setup: (String) -> Void) -> String? {
            let folder = root + "/fault-\(UUID().uuidString)"
            try? files.createDirectory(atPath: folder, withIntermediateDirectories: true)
            let target = folder + "/http-token"
            setup(target)
            defer {
                chmod(target, 0o600)
                try? files.removeItem(atPath: folder)
            }
            do {
                _ = try HTTP.loadOrCreateToken(in: folder)
                return nil
            } catch {
                return (error as? EngineError)?.message ?? error.localizedDescription
            }
        }

        let sentinel = "deadbeefcafebabe00112233445566778899aabbccddeeff001122334455667"
        let symToValid = fault { target in
            try? files.createSymbolicLink(atPath: target, withDestinationPath: path1)
        }
        let symDangling = fault { target in
            try? files.createSymbolicLink(atPath: target, withDestinationPath: root + "/does-not-exist")
        }
        let dirFault = fault { target in
            try? files.createDirectory(atPath: target, withIntermediateDirectories: true)
        }
        let permFaults = [0o640, 0o604, 0o644, 0o620, 0o601].map { perms in
            fault { target in
                _ = files.createFile(atPath: target, contents: Data((sampleTokenHex + "\n").utf8),
                                     attributes: [.posixPermissions: perms])
            }
        }
        let keptUID = HTTP.currentUID
        let wrongOwner = fault { target in
            _ = files.createFile(atPath: target, contents: Data((sampleTokenHex + "\n").utf8),
                                 attributes: [.posixPermissions: 0o600])
            HTTP.currentUID = { getuid() &+ 1 }
        }
        HTTP.currentUID = keptUID

        // What a token may be is checked in `httpOwnToken`; here, that a file which
        // holds none is refused in words that do not repeat it.
        let badContents = [
            "",
            String(sentinel.prefix(15)),                // too short
            sentinel + " " + sentinel,                  // a space
            sentinel + "\"\n",                          // a quote
            sampleTokenHex + "\r\n",                    // CRLF
            sampleTokenHex + "\n\n",                    // two newlines
            String(repeating: sentinel, count: 5),      // too long
        ]
        let contentFaults = badContents.map { text in
            fault { target in
                _ = files.createFile(atPath: target, contents: Data(text.utf8),
                                     attributes: [.posixPermissions: 0o600])
            }
        }
        let allFaults = [symToValid, symDangling, dirFault, wrongOwner] + permFaults + contentFaults
        let neverLeaks = allFaults.compactMap { $0 }.allSatisfy { msg in
            msg.contains("/http-token")
                && !msg.contains(sampleTokenHex)
                && !msg.contains(sampleTokenHex.uppercased())
                && !msg.contains(sentinel.prefix(15))
        }
        check("token file faults (symlinks, directory, permissions, owner, content) all fail naming the file and never the content",
              allFaults.allSatisfy { $0 != nil } && neverLeaks,
              "\(allFaults.map { $0 ?? "ALLOWED" })")

        var flippedFirst = sampleTokenBytes; flippedFirst[0] ^= 1
        var flippedMiddle = sampleTokenBytes; flippedMiddle[31] ^= 1
        var flippedLast = sampleTokenBytes; flippedLast[63] ^= 1
        check("tokenMatches checks all 64 bytes of the token made here",
              HTTP.tokenMatches(sampleTokenBytes[...], sampleTokenBytes)
                && !HTTP.tokenMatches(flippedFirst[...], sampleTokenBytes)
                && !HTTP.tokenMatches(flippedMiddle[...], sampleTokenBytes)
                && !HTTP.tokenMatches(flippedLast[...], sampleTokenBytes)
                && !HTTP.tokenMatches(sampleTokenBytes.dropLast(), sampleTokenBytes)
                && !HTTP.tokenMatches((sampleTokenBytes + [0x30])[...], sampleTokenBytes)
                && !HTTP.tokenMatches([][...], sampleTokenBytes))
    }

    // MARK: 4. plist byte-for-byte, install/remove without stand-in and via launchctl seam, status

    private static func httpAgentAndStatus(_ scratch: String) {
        let entry = Config.entry
        let expectedWithEnv = """
            <?xml version="1.0" encoding="UTF-8"?>
            <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
            <plist version="1.0">
            <dict>
            \t<key>EnvironmentVariables</key>
            \t<dict>
            \t\t<key>CODEX_HOME</key>
            \t\t<string>/tmp/ch</string>
            \t\t<key>CUA_MCP_POLICY</key>
            \t\t<string>/tmp/st/p.json</string>
            \t\t<key>CUA_MCP_STATE_DIR</key>
            \t\t<string>/tmp/st</string>
            \t</dict>
            \t<key>KeepAlive</key>
            \t<true/>
            \t<key>Label</key>
            \t<string>com.codex-computer-use.http</string>
            \t<key>ProgramArguments</key>
            \t<array>
            \t\t<string>\(entry)</string>
            \t\t<string>--http</string>
            \t\t<string>--port</string>
            \t\t<string>48123</string>
            \t\t<string>--bind</string>
            \t\t<string>127.0.0.1</string>
            \t</array>
            \t<key>RunAtLoad</key>
            \t<true/>
            \t<key>StandardErrorPath</key>
            \t<string>/tmp/st/http.log</string>
            \t<key>StandardOutPath</key>
            \t<string>/dev/null</string>
            \t<key>ThrottleInterval</key>
            \t<integer>10</integer>
            </dict>
            </plist>

            """
        let gotWithEnv = HTTP.agentPlistText(port: 48_123, environment: [
            "HOME": "/Users/test",
            "CUA_MCP_STATE_DIR": "/tmp/st",
            "CUA_MCP_POLICY": "/tmp/st/p.json",
            "CODEX_HOME": "/tmp/ch",
            "PATH": "/custom/bin",
            "CUA_HTTP_PORT": "48123",
            "SECRET": sampleTokenHex,
        ])
        let gotBareEnv = HTTP.agentPlistText(port: 47_318, environment: ["HOME": "/Users/test"])
        check("the HTTP LaunchAgent plist matches byte for byte and forwards only the three allowed variables",
              gotWithEnv == expectedWithEnv
                && gotBareEnv.contains("<key>EnvironmentVariables</key>\n\t<dict/>\n")
                && gotBareEnv.contains("<string>/Users/test/.codex-computer-use/http.log</string>")
                && !gotWithEnv.contains(sampleTokenHex)
                && !gotWithEnv.contains("/custom/bin"),
              gotWithEnv)

        // Install, remove and status under isolated HOME/state and launchctl seam.
        let keptStandIn = Guard.standIn
        let keptLaunchctl = HTTP.runLaunchctl
        let keptPause = HTTP.pause
        var pauses = 0
        HTTP.pause = { _ in pauses += 1 }
        let envKeys = ["HOME", "CUA_MCP_STATE_DIR", "CUA_MCP_POLICY", "CUA_HTTP_PORT"]
        let keptEnv = envKeys.map { ($0, Config.environment[$0]) }
        defer {
            Guard.standIn = keptStandIn
            HTTP.runLaunchctl = keptLaunchctl
            HTTP.pause = keptPause
            for (k, v) in keptEnv {
                if let v { setenv(k, v, 1) } else { unsetenv(k) }
            }
        }

        let root = scratch + "/http-agent"
        let home = root + "/home", state = root + "/state"
        setenv("HOME", home, 1)
        setenv("CUA_MCP_STATE_DIR", state, 1)
        setenv("CUA_MCP_POLICY", state + "/policy.json", 1)
        unsetenv("CUA_HTTP_PORT")

        var launchctlCalls: [[String]] = []
        var printResult = Shell.Result(status: 113, out: "", err: "Could not find service")
        HTTP.runLaunchctl = { args in
            launchctlCalls.append(args)
            if args.first == "print" { return printResult }
            return Shell.Result(status: 0, out: "", err: "")
        }

        // First: read-only status before anything exists creates no directories or files!
        let initialStatus = HTTP.status()
        check("httpStatus changes nothing on disk when neither plist nor state folder exists",
              initialStatus["installed"] as? Bool == false
                && initialStatus["loaded"] as? Bool == false
                && initialStatus["state"] is NSNull
                && initialStatus["pid"] is NSNull
                && initialStatus["port"] as? Int == 47_318
                && initialStatus["url"] as? String == "http://127.0.0.1:47318/mcp"
                && initialStatus["tokenFile"] as? String == state + "/http-token"
                && initialStatus["tokenPresent"] as? Bool == false
                && !FileManager.default.fileExists(atPath: state),
              JSON.dumps(initialStatus))

        // Without stand-in: install and remove refuse before touching files or launchctl.
        launchctlCalls.removeAll()
        Guard.standIn = nil
        let noStandInstall = HTTP.installAgent(port: 49_000)
        let noStandRemove = HTTP.uninstallAgent()
        check("without a stand-in, install and remove refuse before any launchctl call or file change",
              !noStandInstall.ok && noStandInstall.detail == Guard.noStandIn
                && !noStandRemove.0 && noStandRemove.1 == Guard.noStandIn
                && launchctlCalls.isEmpty
                && !FileManager.default.fileExists(atPath: HTTP.agentPlistPath())
                && !FileManager.default.fileExists(atPath: state + "/http-token"))

        // With stand-in: install writes plist & token, runs bootout + bootstrap, never includes token.
        Guard.standIn = keptStandIn
        let installed = HTTP.installAgent(port: 49_100)
        let tokenText = (Files.text(state + "/http-token") ?? "").trimmingCharacters(in: .newlines)
        let answerDump = JSON.dumps(installed.answer)
        check("installAgent creates token, writes plist, reloads via launchctl, and never outputs the token",
              installed.ok
                && installed.answer?["label"] as? String == HTTP.agentLabel
                && installed.answer?["port"] as? Int == 49_100
                && installed.answer?["url"] as? String == "http://127.0.0.1:49100/mcp"
                && installed.answer?["tokenFile"] as? String == state + "/http-token"
                && tokenText.count == 64 && !answerDump.contains(tokenText)
                && launchctlCalls == [
                    ["bootout", HTTP.agentTarget()],
                    ["print", HTTP.agentTarget()],
                    ["bootstrap", Guard.domain(), HTTP.agentPlistPath()],
                ] && pauses == 0,
              answerDump)

        // Status while loaded & running, even when called from a process without stand-in (CUAConsole).
        printResult = Shell.Result(
            status: 0,
            out: "\(HTTP.agentTarget()) = {\n\tactive count = 1\n\tstate = running\n\tpid = 4242\n\tendpoints = {\n\t\tstate = active\n\t}\n}\n",
            err: ""
        )
        Guard.standIn = nil
        let runningStatus = HTTP.status()
        let statusDump = JSON.dumps(runningStatus)
        check("httpStatus reports plist port, launchd state and pid (also without a stand-in), never the token",
              runningStatus["installed"] as? Bool == true
                && runningStatus["loaded"] as? Bool == true
                && runningStatus["state"] as? String == "running"
                && runningStatus["pid"] as? Int == 4242
                && runningStatus["port"] as? Int == 49_100
                && runningStatus["url"] as? String == "http://127.0.0.1:49100/mcp"
                && runningStatus["tokenPresent"] as? Bool == true
                && !statusDump.contains(tokenText),
              statusDump)

        // Remove unloads, deletes plist and token; running a second time when absent still succeeds.
        Guard.standIn = keptStandIn
        launchctlCalls.removeAll()
        let running = printResult
        let gone = Shell.Result(status: 113, out: "", err: "Could not find service")
        printResult = gone
        // What a replacement of the token that was cut short leaves behind holds a token too.
        let halfWritten = state + "/http-token.new"
        try? (sampleTokenHex + "\n").write(toFile: halfWritten, atomically: false, encoding: .utf8)
        let wasThere = Config.isFile(halfWritten)
        let removed1 = HTTP.uninstallAgent()
        let removed2 = HTTP.uninstallAgent()
        let leave = [["bootout", HTTP.agentTarget()], ["print", HTTP.agentTarget()]]
        check("uninstallAgent unloads and deletes plist and token, a half-written token with them, and succeeds when nothing is left",
              removed1.0 && removed2.0
                && !FileManager.default.fileExists(atPath: HTTP.agentPlistPath())
                && !FileManager.default.fileExists(atPath: state + "/http-token")
                && wasThere && !FileManager.default.fileExists(atPath: halfWritten)
                && launchctlCalls == leave + leave && pauses == 0)

        // launchd answers bootout before the job is gone: it still prints for a while, and
        // a bootstrap in that while is refused. Scripted here; measured on a real launchd.
        let busy = Shell.Result(status: 5, out: "", err: "Bootstrap failed: 5: Input/output error\n")
        var stillPrinted = 0, stillRefused = 0
        var refusal = busy
        HTTP.runLaunchctl = { args in
            launchctlCalls.append(args)
            switch args.first {
            case "bootout":
                return Shell.Result(status: 0, out: "", err: "")
            case "print":
                if stillPrinted > 0 { stillPrinted -= 1; return running }
                return gone
            case "bootstrap":
                if stillPrinted > 0 { return busy }
                if stillRefused > 0 { stillRefused -= 1; return refusal }
                return Shell.Result(status: 0, out: "", err: "")
            default:
                return nil
            }
        }
        func asked(_ verb: String) -> Int { launchctlCalls.filter { $0.first == verb }.count }

        launchctlCalls.removeAll()
        (pauses, stillPrinted, stillRefused) = (0, 3, 2)
        let patient = HTTP.installAgent(port: 49_100)
        check("a job on its way out is waited for, and a bootstrap launchd refuses for the moment is asked again",
              patient.ok && asked("bootout") == 1 && asked("print") == 4 && asked("bootstrap") == 3 && pauses == 5
                && launchctlCalls.firstIndex { $0.first == "bootstrap" } == 5,
              "\(patient.detail): \(launchctlCalls.map { $0[0] }.joined(separator: " ")), \(pauses) pauses")

        launchctlCalls.removeAll()
        (pauses, stillPrinted, stillRefused) = (0, 0, 1)
        refusal = Shell.Result(status: 119, out: "", err: "Bootstrap failed: 119: Service is disabled\n")
        let disabled = HTTP.installAgent(port: 49_100)
        check("any other failure of bootstrap is reported at once, in launchctl's words",
              !disabled.ok && disabled.detail == "launchctl bootstrap failed: Bootstrap failed: 119: Service is disabled"
                && asked("bootstrap") == 1 && pauses == 0, disabled.detail)

        launchctlCalls.removeAll()
        (pauses, stillPrinted, stillRefused) = (0, 1_000, 1_000)
        refusal = busy
        let stuck = HTTP.installAgent(port: 49_100)
        let bound = HTTP.goneSteps
        check("a job that never goes is not waited for for ever",
              !stuck.ok && stuck.detail.contains("Input/output error") && pauses == 2 * bound
                && asked("print") == bound + 1 && asked("bootstrap") == bound + 1,
              "\(stuck.detail), \(pauses) pauses, \(asked("print")) prints, \(asked("bootstrap")) bootstraps")

        launchctlCalls.removeAll()
        (pauses, stillPrinted, stillRefused) = (0, 2, 0)
        let leaving = HTTP.uninstallAgent()
        check("removing comes back when launchd has let the job go, so that the next install finds it gone",
              leaving.0 && launchctlCalls.map { $0[0] } == ["bootout", "print", "print", "print"] && pauses == 2
                && !FileManager.default.fileExists(atPath: HTTP.agentPlistPath())
                && !FileManager.default.fileExists(atPath: state + "/http-token"),
              launchctlCalls.map { $0[0] }.joined(separator: " "))
    }

    // MARK: 5. refusal audit throttle (one line, then at most one every ten minutes)

    private static func httpRefusalThrottle(_ scratch: String) {
        let auditFile = scratch + "/http-refused-audit.jsonl"
        try? FileManager.default.removeItem(atPath: auditFile)
        let policy = (try? Policy.from(["audit": ["enabled": true, "path": auditFile]])) ?? Policy()
        let disabled = (try? Policy.from(["audit": ["enabled": false, "path": auditFile]])) ?? Policy()

        var clock: TimeInterval = 1_000
        let throttle = HTTP.RefusalThrottle(window: 600, now: { clock })

        throttle.record("token", policy: policy)          // the first: written at once
        clock = 1_010
        throttle.record("token", policy: policy)          // counted
        clock = 1_025
        throttle.record("origin", policy: policy)         // another reason is no new line
        clock = 1_599.9
        throttle.record("token", policy: policy)          // counted
        throttle.record("host", policy: disabled)         // counted; this policy is not read
        clock = 1_600
        throttle.record("token", policy: policy)          // ten minutes on: one line for all of it
        clock = 1_700
        throttle.flush(policy: policy)                    // nothing counted: no line
        throttle.record("path", policy: policy)           // counted
        throttle.flush(policy: policy)                    // stopping: written now
        clock = 2_400
        throttle.record("token", policy: disabled)        // due, but the audit log is off

        let lines = (Files.text(auditFile) ?? "").split(separator: "\n").compactMap {
            JSON.object(String($0))
        }
        let counted = lines.map { ($0["counts"] as? [String: Int]) ?? [:] }
        check("refusals are one audit line at first, then one every ten minutes at most, with a count per reason",
              counted == [["token": 1], ["token": 3, "origin": 1, "host": 1], ["path": 1]]
                && lines.allSatisfy { $0["event"] as? String == "http_refused" && Set($0.keys) == ["event", "counts", "ts"] },
              JSON.dumps(lines))
    }

    // MARK: 6. shared MCP dispatcher matches StdioServer byte for byte

    private static func httpSharedDispatch() {
        guard let service = try? Service(oneShot: true) else {
            check("Service initialises for shared MCP dispatch check", false)
            return
        }
        let stdio = StdioServer(service)
        let cases: [(Any, String, [String: Any])] = [
            (1, "initialize", ["protocolVersion": "2025-06-18"]),
            (2, "initialize", ["protocolVersion": "2025-03-26"]),
            (3, "initialize", ["protocolVersion": "1999-01-01"]),
            ("four", "ping", [:]),
            (5, "tools/list", [:]),
            (6, "resources/list", [:]),
            (7, "prompts/list", [:]),
            (8, "sampling/createMessage", [:]),
            (9, "tools/call", ["name": "click", "arguments": [String: Any]()]),
        ]
        var allMatch = true
        for (id, method, params) in cases {
            let shared = JSON.dumps(MCP.response(id: id, method: method, params: params, service: service))
            let expected: String
            do {
                let res = try stdio.dispatch(method, params)
                expected = JSON.dumps(["jsonrpc": "2.0", "id": id, "result": res])
            } catch {
                let why = (error as? EngineError)?.message ?? error.localizedDescription
                expected = JSON.dumps(["jsonrpc": "2.0", "id": id,
                                       "error": ["code": -32603, "message": why] as [String: Any]])
            }
            if shared != expected { allMatch = false }
        }
        check("the shared MCP dispatcher produces the exact JSON-RPC responses StdioServer writes", allMatch)
    }

    // MARK: 6b. server FIFO queue (1 + 8 waiting, 10th -> 503 Retry-After: 1), idle release & log rollover

    private final class TrackingBrowser: BrowserClient {
        var closedCount = 0
        func info() throws -> [String: Any] { [:] }
        func heldTabs() -> [Any] { [] }
        func tabs() throws -> [[String: Any]] { [] }
        func tabContext(_ tab: Any?, expectedURL: Any?) throws -> [String: Any] { [:] }
        func claimTab(_ tab: Any?) throws -> [String: Any] { [:] }
        func release() throws -> [Any] { [] }
        func navigate(_ tab: Any?, _ url: Any?) throws -> [String: Any] { [:] }
        func click(_ tab: Any?, _ selector: Any?, host: String?) throws -> [String: Any] { [:] }
        func close() { closedCount += 1 }
        func abandon() { closedCount += 1 }
    }

    private static func httpServerQueueAndIdle(_ scratch: String) {
        guard let service = try? Service(oneShot: true) else {
            check("Service initialises for HTTP server queue check", false)
            return
        }
        let firstEntered = DispatchSemaphore(value: 0)
        let releaseFirst = DispatchSemaphore(value: 0)
        let orderLock = NSLock()
        var executedOrder: [Int] = []

        let server = HTTP.Server(port: samplePort, token: sampleTokenBytes, service: service,
                                 idle: 1, log: { _ in })

        func callListApps(_ id: Int) -> HTTP.Answer? {
            let decision: HTTP.Decision = .dispatch(
                message: ["jsonrpc": "2.0", "id": id, "method": "list_apps"],
                id: id,
                method: "tools/call",
                params: ["name": "list_apps", "arguments": [String: Any]()]
            )
            return server.evaluate(decision).answer
        }

        // The first call to reach the service stays there until it is let go.
        service.transport = { _, _, _ in
            orderLock.lock()
            let seq = executedOrder.count + 1
            executedOrder.append(seq)
            orderLock.unlock()
            if seq == 1 {
                firstEntered.signal()
                releaseFirst.wait()
            }
            return ["ok": true, "result": [Any]()]
        }

        let doneGroup = DispatchGroup()
        let replyLock = NSLock()
        var statuses: [Int: Int] = [:]
        var completionOrder: [Int] = []

        // Start request #1 (active inside engine).
        doneGroup.enter()
        Thread.detachNewThread {
            let ans = callListApps(1)
            replyLock.lock()
            statuses[1] = ans?.status
            completionOrder.append(1)
            replyLock.unlock()
            doneGroup.leave()
        }
        _ = firstEntered.wait(timeout: .now() + 3)

        // Enqueue requests #2..#9 one by one so their arrival order is deterministic (8 waiting).
        for idx in 2...9 {
            doneGroup.enter()
            Thread.detachNewThread {
                let ans = callListApps(idx)
                replyLock.lock()
                statuses[idx] = ans?.status
                completionOrder.append(idx)
                replyLock.unlock()
                doneGroup.leave()
            }
            usleep(15_000)
        }

        // Request #10 arrives when 1 is active and 8 are waiting -> 503 with Retry-After: 1.
        let tenth = callListApps(10)

        releaseFirst.signal()
        _ = doneGroup.wait(timeout: .now() + 5)

        check("engine queue holds at most 8 waiting requests in FIFO order and answers the next 503 with Retry-After: 1",
              tenth?.status == 503
                && tenth?.headerMap["Retry-After"] == "1"
                && (1...9).allSatisfy { statuses[$0] == 200 }
                && completionOrder == Array(1...9),
              "10th=\(tenth?.status ?? -1) order=\(completionOrder)")

        // Idle release: after 1 s without engine activity, releaseIdleEngineIfNeeded shuts down service resources.
        let tracker = TrackingBrowser()
        service.browser = tracker
        usleep(1_100_000)
        server.releaseIdleEngineIfNeeded()
        check("after CUA_HTTP_IDLE seconds without a call, the server releases the bridge and browser client",
              tracker.closedCount == 1 && service.browser == nil)

        // http.log rollover at 256 KB.
        let logFile = HTTP.logPath()
        _ = FileManager.default.createFile(atPath: logFile,
                                           contents: Data(repeating: 0x61, count: HTTP.logMaxBytes + 100))
        HTTP.Server.rollOverLogFile()
        check("http.log rolls over to http.log.1 once it outgrows 256 KB",
              Files.size(logFile + ".1") == HTTP.logMaxBytes + 100 && !Config.isFile(logFile))
        try? FileManager.default.removeItem(atPath: logFile + ".1")

        // Nothing a client sends reaches the log: the file is one that anyone holding
        // the token could otherwise write lines into.
        var said: [String] = []
        let quiet = HTTP.Server(port: samplePort, token: sampleTokenBytes, service: service, idle: 0,
                                log: { line in orderLock.lock(); said.append(line); orderLock.unlock() })
        let marker = "zq9-marker"
        let unknown = quiet.evaluate(.dispatch(message: [:], id: 1, method: "nope\n" + marker, params: [:])).answer
        let failing = quiet.evaluate(.dispatch(message: [:], id: 2, method: "tools/call",
                                               params: ["name": marker, "arguments": [marker: marker]])).answer
        check("over HTTP a method nobody knows and a tool nobody knows are answered, and neither is logged",
              unknown?.status == 200 && (unknown?.body.contains("-32603") ?? false)
                && failing?.status == 200 && said.isEmpty,
              "\(unknown?.status ?? -1) \(failing?.status ?? -1) \(said)")

        // Stopping with one request in the engine and one waiting: the waiting one
        // leaves unanswered, and the turn stays with the one that has it.
        let entered = DispatchSemaphore(value: 0), letGo = DispatchSemaphore(value: 0)
        var reached = 0
        service.transport = { _, _, _ in
            orderLock.lock()
            reached += 1
            let first = reached == 1
            orderLock.unlock()
            if first {
                entered.signal()
                letGo.wait()
            }
            return ["ok": true, "result": [Any]()]
        }
        let stopped = HTTP.Server(port: samplePort, token: sampleTokenBytes, service: service, idle: 0, log: { _ in })
        let pending = DispatchGroup()
        var answered: [String: Int] = [:]
        for name in ["active", "queued"] {
            pending.enter()
            Thread.detachNewThread {
                let answer = stopped.evaluate(.dispatch(
                    message: [:], id: 1, method: "tools/call",
                    params: ["name": "list_apps", "arguments": [String: Any]()])).answer
                replyLock.lock()
                answered[name] = answer?.status ?? 0
                replyLock.unlock()
                pending.leave()
            }
            if name == "active" { _ = entered.wait(timeout: .now() + 3) } else { usleep(60_000) }
        }
        stopped.stop()
        usleep(150_000)
        replyLock.lock()
        let queuedLeft = answered["queued"] == 0, activeStillThere = answered["active"] == nil
        replyLock.unlock()
        let heldMeanwhile = stopped.engineBusy
        letGo.signal()
        _ = pending.wait(timeout: .now() + 5)
        check("a request waiting when the server stops leaves unanswered, and the turn stays with the one in the engine",
              queuedLeft && activeStillThere && heldMeanwhile && !stopped.engineBusy && answered["active"] == 200,
              "queued left: \(queuedLeft), held: \(heldMeanwhile), then busy: \(stopped.engineBusy), \(answered)")

        // A request that waited while its client gave up is not run when its turn comes.
        let busy = DispatchSemaphore(value: 0), proceed = DispatchSemaphore(value: 0)
        reached = 0
        service.transport = { _, _, _ in
            orderLock.lock()
            reached += 1
            let first = reached == 1
            orderLock.unlock()
            if first {
                busy.signal()
                proceed.wait()
            }
            return ["ok": true, "result": [Any]()]
        }
        let patient = HTTP.Server(port: samplePort, token: sampleTokenBytes, service: service, idle: 0, log: { _ in })
        let listApps: HTTP.Decision = .dispatch(message: [:], id: 1, method: "tools/call",
                                                params: ["name": "list_apps", "arguments": [String: Any]()])
        let both = DispatchGroup()
        var outcome: [String: Int] = [:]
        for (name, left) in [("first", false), ("left", true), ("stayed", false)] {
            both.enter()
            Thread.detachNewThread {
                let answer = patient.evaluate(listApps, gone: { left }).answer
                replyLock.lock()
                outcome[name] = answer?.status ?? 0
                replyLock.unlock()
                both.leave()
            }
            if name == "first" { _ = busy.wait(timeout: .now() + 3) } else { usleep(60_000) }
        }
        proceed.signal()
        _ = both.wait(timeout: .now() + 5)
        orderLock.lock()
        let ran = reached
        orderLock.unlock()
        check("a request whose client left while it waited is not run; the one behind it is",
              outcome == ["first": 200, "left": 0, "stayed": 200] && ran == 2, "\(outcome) ran \(ran)")
        service.transport = nil

        check("a line for http.log is one short line whatever an engine message carries",
              HTTP.Server.oneLine("opening one for a\nb\r[forged]\u{2028}c\u{0}d\u{1B}[31m") == "opening one for a b [forged] c d [31m"
                && HTTP.Server.oneLine(String(repeating: "é", count: 5_000)).unicodeScalars.count == 300)
        check("an idle time too large for a number of seconds is a very long one, not a crash",
              HTTP.idleSeconds(["CUA_HTTP_IDLE": "1e300"]) == 1_000_000_000
                && HTTP.idleSeconds(["CUA_HTTP_IDLE": "-1e300"]) == 0
                && Daemon.idleSeconds(["CUA_DAEMON_IDLE": "1e300"]) == 1_000_000_000
                && Daemon.idleSeconds(["CUA_DAEMON_IDLE": "nan"]) == Daemon.defaultIdle)
    }

    // MARK: 7. CLI option parsing, port/idle resolution and daemon settings digest

    private static func httpCommandLine() {
        func problem(_ args: [String]) -> String? {
            var opts = CommandLineTool.Options()
            return CommandLineTool.parse(args, into: &opts)
        }
        check("--http, --install-http, --remove-http, --http-status and --port validate strictly",
              problem(["--http"]) == nil
                && problem(["--http", "--port", "1024"]) == nil
                && problem(["--http", "--port=65535", "--screenshots", "off"]) == nil
                && problem(["--install-http", "--port", "47318"]) == nil
                && problem(["--remove-http"]) == nil
                && problem(["--http-status"]) == nil
                && problem(["--http", "--port"]) != nil
                && problem(["--http", "--port", "1023"]) != nil
                && problem(["--http", "--port", "65536"]) != nil
                && problem(["--http", "--port", "0"]) != nil
                && problem(["--http", "--port", "-1"]) != nil
                && problem(["--http", "--port", "abc"]) != nil
                && problem(["--port", "47318"]) != nil
                && problem(["--remove-http", "--port", "47318"]) != nil
                && problem(["--http=1"]) != nil)

        check("resolvePort and idleSeconds honour defaults, environment and bounds",
              HTTP.resolvePort("48000", environment: ["CUA_HTTP_PORT": "bad"]).0 == 48_000
                && HTTP.resolvePort(nil, environment: ["CUA_HTTP_PORT": "48001"]).0 == 48_001
                && HTTP.resolvePort(nil, environment: [:]).0 == 47_318
                && HTTP.resolvePort(nil, environment: ["CUA_HTTP_PORT": "80"]).0 == nil
                && HTTP.resolvePort(nil, environment: ["CUA_HTTP_PORT": "nope"]).0 == nil
                && HTTP.idleSeconds([:]) == 600
                && HTTP.idleSeconds(["CUA_HTTP_IDLE": "0"]) == 0
                && HTTP.idleSeconds(["CUA_HTTP_IDLE": "-3"]) == 0
                && HTTP.idleSeconds(["CUA_HTTP_IDLE": "45"]) == 45
                && HTTP.idleSeconds(["CUA_HTTP_IDLE": "bad"]) == 600)

        let base = ["CUA_MCP_POLICY": "/a", "CODEX_HOME": "/b"]
        check("CUA_HTTP_PORT and CUA_HTTP_IDLE do not split the CLI daemon's settings digest",
              Daemon.settings(base) == Daemon.settings(base.merging(["CUA_HTTP_PORT": "49000", "CUA_HTTP_IDLE": "10"]) { $1 }))
    }
}
