# Security policy

## Supported versions

Only the latest release is supported.

## Reporting a vulnerability

Use GitHub private vulnerability reporting for a concrete vulnerability in the supported production path. Include the affected version or commit, expected and observed behaviour, and a small non-sensitive reproduction.

Do not include credentials, tokens, private content, screenshots, raw app-state payloads, elicitation contents or audit files. Do not open a public issue before the report has been assessed.

## The HTTP transport

Off unless you turn it on (`cua --install-http`, or the switch in CUA Console). It listens on `127.0.0.1` only, and a client that holds the token in `~/.codex-computer-use/http-token` can then drive this Mac, under the same policy and approval rules as a client on stdio. What it does not protect against, by design:

- **The server does not prove who it is.** While it is not running (before the login items load, after a crash, after `--remove-http`), another local process can listen on the port and be sent the token by a client. Register `http://127.0.0.1:<port>/mcp`, never `localhost`: that name may reach `::1`, where the server does not listen and anyone may. To replace the token: `cua --remove-http`, `cua --install-http`, register the clients again.
- **Registering a client copies the token** into that client's configuration, and into the arguments of the command that registers it. From then on it is as safe as that file.
- **Every client with the token is the same caller.** An approval given to one holds for all of them, and the approval dialog does not say which one asked.
- **Any local process, another user's included, can hold all 16 connections** and keep clients out. It cannot call a tool.

On a Mac shared with people you do not trust, leave it off and use stdio.
