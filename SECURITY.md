# Security policy

## Supported versions

Only the latest release is supported.

## Reporting a vulnerability

Use GitHub private vulnerability reporting for a concrete vulnerability in the supported production path. Include the affected version or commit, expected and observed behaviour, and a small non-sensitive reproduction.

Do not include credentials, tokens, private content, screenshots, raw app-state payloads, elicitation contents or audit files. Do not open a public issue before the report has been assessed.

## The HTTP transport

Off unless you turn it on (`cua --install-http`, or the switch in CUA Console). It listens on `127.0.0.1` unless you give it another address, and a client that holds the token in `~/.codex-computer-use/http-token` can then drive this Mac, under the same policy and approval rules as a client on stdio. What it does not protect against, by design:

- **The server does not prove who it is.** While it is not running (before the login items load, after a crash, after `--remove-http`), another local process can listen on the port and be sent the token by a client. Register `http://127.0.0.1:<port>/mcp`, never `localhost`: that name may reach `::1`, where the server does not listen and anyone may. To replace the token: `cua --new-http-token` (or `--set-http-token` for one of your own), then register the clients again. Moving the listener to another port or address replaces the token by itself, because the place it leaves stays empty for anyone to listen on; a client still registered there goes on sending what it has.
- **Registering a client copies the token** into that client's configuration, and into the arguments of the command that registers it. From then on it is as safe as that file.
- **Every client with the token is the same caller.** An approval given to one holds for all of them, and the approval dialog does not say which one asked.
- **Any local process, another user's included, can hold all 16 connections** and keep clients out. It cannot call a tool.
- **On any address but `127.0.0.1` (`--bind`, or the fields in CUA Console) it is plain HTTP on a network.** Whoever can see the traffic reads the token and then drives this Mac; whoever can reach the port can hold its 16 connections and guess at the token. There is no TLS and no limit on guesses. Use such an address only on a network you control (a VPN or a tunnel's own interface is the usual case), give it a long random token, and prefer one address to `0.0.0.0`. On `0.0.0.0` the server holds each address this Mac has with a socket of its own, so that no other process can listen there; an address the Mac gets later is held within about two seconds, and until then another process of yours can take it and be sent the token. A token of your own (`cua --set-http-token`) is as strong as you make it: 16 characters is the least it accepts, not a recommendation.

On a Mac shared with people you do not trust, leave it off and use stdio.
