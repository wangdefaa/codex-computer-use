# Security policy

## Supported versions

Only the latest release is supported.

## Reporting a vulnerability

Use GitHub private vulnerability reporting for a concrete vulnerability in the supported production path. Include the affected version or commit, expected and observed behaviour, and a small non-sensitive reproduction.

Do not include credentials, tokens, private content, screenshots, raw app-state payloads, elicitation contents or audit files. Do not open a public issue before the report has been assessed.

## Apps the agent runs in

Computer Use never drives CUA Console, the apps on the caller's parent-process chain (the terminal or agent app it was started from), or a fixed list of terminals and agent apps. No policy or approval lifts that. It keeps an agent from clicking its own permission prompts by habit or because a web page told it to. It is not a boundary against an agent that sets out to get around it:

- **The chain is the caller's own.** A caller that starts a helper detached from its parent chain is judged by the fixed list alone. So is every HTTP client, which is not a local process to begin with.
- **Editors and IDEs are not on the fixed list.** One that hosts the agent is refused through the chain; to a caller started elsewhere it is an ordinary app.
- **A terminal multiplexer breaks the chain.** Inside tmux or screen the ancestor is the multiplexer's server, not the terminal. The fixed list still covers the common terminals.
- **An agent in a browser tab is a web page.** The rule knows apps, not sites: keep the agent's own site off `browser.write`.
- **The check is made on the app as it was found.** The engine hands the service the app's path; an app the user allowed that is swapped for a link to another one between the check and the action is not caught. This needs an allowed app the agent can replace, or `open` mode.

Keep apps that can run commands or approve things out of `allow`, and stay out of `open` mode.

## The installer

`tools/install.sh` installs whatever the release holds. It checks the download against the SHA-256
published beside it, which catches a damaged download and nothing more: the sum comes from where
the archive does. The app is signed ad hoc and not notarized, so macOS vouches for nothing either,
and a copy downloaded from the terminal is opened without a question. Installing this way is
trusting this repository's releases. Read the script first, or build from source.

## The HTTP transport

Off unless you turn it on (`cua --install-http`, or the switch in CUA Console). It listens on `127.0.0.1` unless you give it another address, and a client that holds the token in `~/.codex-computer-use/http-token` can then drive this Mac, under the same policy and approval rules as a client on stdio. What it does not protect against, by design:

- **The server does not prove who it is.** While it is not running (before the login items load, after a crash, after `--remove-http`), another local process can listen on the port and be sent the token by a client. Register `http://127.0.0.1:<port>/mcp`, never `localhost`: that name may reach `::1`, where the server does not listen and anyone may. To replace the token: `cua --new-http-token` (or `--set-http-token` for one of your own), then register the clients again. Moving the listener to another port or address replaces the token by itself, because the place it leaves stays empty for anyone to listen on; a client still registered there goes on sending what it has.
- **Registering a client copies the token** into that client's configuration, and into the arguments of the command that registers it. From then on it is as safe as that file.
- **Every client with the token is the same caller.** An approval given to one holds for all of them, and the approval dialog does not say which one asked.
- **Any local process, another user's included, can hold all 16 connections** and keep clients out. It cannot call a tool.
- **On any address but `127.0.0.1` (`--bind`, or the fields in CUA Console) it is plain HTTP on a network.** Whoever can see the traffic reads the token and then drives this Mac; whoever can reach the port can hold its 16 connections and guess at the token. There is no TLS and no limit on guesses. Use such an address only on a network you control (a VPN or a tunnel's own interface is the usual case), give it a long random token, and prefer one address to `0.0.0.0`. On `0.0.0.0` the server holds each address this Mac has with a socket of its own, so that no other process can listen there; an address the Mac gets later is held within about two seconds, and until then another process of yours can take it and be sent the token. A token of your own (`cua --set-http-token`) is as strong as you make it: 16 characters is the least it accepts, not a recommendation.

On a Mac shared with people you do not trust, leave it off and use stdio.
