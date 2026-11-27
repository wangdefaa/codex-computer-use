# Setup reference

Read this only when the steps in `SKILL.md` §9 are not enough.

## What a runtime is

Two OpenAI components (three files) must exist on disk:

| Component | Where it lives inside a runtime tree |
|---|---|
| `SkyComputerUseService` | `Codex Computer Use.app/` |
| `node_repl` + `node` | `bin/` |

## Where the tool looks

In this order. `"$CUA" --vendor` prints every candidate, with `<-` on the one in use:

```
1. CUA_VENDOR_DIRS / CUA_VENDOR_DIR     explicit; wins outright
2. ~/.codex-computer-use                per-user install (~/.codex-computer-use/vendor/macos)
3. <repo>/vendor/macos                  a checkout, walking up from the tool
4. components installed by Codex        ~/.codex/computer-use/…, the Codex app bundle
```

Location 2 is found no matter where the tool itself lives, so a copied skill folder
keeps working once a per-user runtime exists. Otherwise point `CUA_VENDOR_DIR` at an
existing tree, or rely on an installed Codex.

## Installing a runtime

Both routes put OpenAI binaries on the user's machine: get the user's consent first.

From an installed Codex:

```bash
"$CUA" --install-vendor                    # -> ~/.codex-computer-use/vendor/macos
"$CUA" --install-vendor /some/dir          # explicit destination
"$CUA" --install-vendor --force            # replace an existing copy
```

From OpenAI's distribution feed (no Codex needed; a download of about 620 MB):

```bash
"$CUA" --vendor-list                 # builds on offer
"$CUA" --fetch-vendor --dry-run      # resolve the plan, download nothing
"$CUA" --fetch-vendor                # the project-verified build
"$CUA" --fetch-vendor latest         # newest published build
"$CUA" --fetch-vendor --force        # replace an existing tree
```

## How a runtime is verified

- **Download**: the archive must match OpenAI's Ed25519 signature before anything is
  extracted.
- **Both routes**: every component must pass `codesign --verify --strict` and carry
  OpenAI's team identifier `2DC432GLL2`.

A failed check aborts the install. Report it to the user; never work around it.

## The service

The service runs as a LaunchAgent, which the tool installs and starts on demand. The
Codex desktop app does not need to be running, and the bundled app-server shim
replaces the `codex` CLI.

```bash
"$CUA" --preflight        # resolve everything, start the service if needed
"$CUA" --status           # live bridge and service state
"$CUA" --vendor           # every runtime location probed, and which one won
"$CUA" --install-agent    # (re)install the LaunchAgent that runs the service
"$CUA" --remove-agent     # undo that (stops the CLI daemon too)
"$CUA" --stop-daemon      # end the CLI daemon now
```

The service exits when its last client disconnects. Over MCP it stays up for the whole
session and a call takes 0.01–0.3 s. The CLI keeps it up as well: the first `--call`
leaves a daemon behind — this same program, started with `--daemon` — that holds the
connection, so the first call takes 1–2 s and later ones about 0.1 s. The daemon is
only a shortcut: it reads the policy again for every call, shows the same approval
dialog, writes the same audit log, serves only this user and callers with the same
`CUA_*` / `CODEX_*` settings, and takes one request at a time (a caller that finds it
busy does the work itself). It exits after ten idle minutes; `CUA_DAEMON_IDLE` sets
that in seconds, and `0` turns the daemon off — every call then starts the service
again, about 0.6 s, or 1.6 s back to back because launchd keeps one second between two
starts. Its stderr goes to `<state>/daemon.log`.

To register the MCP server in Claude Code for every project (this edits the user's
Claude configuration, so ask first):

```bash
claude mcp add --scope user codex-computer-use -- "$CUA"
```
