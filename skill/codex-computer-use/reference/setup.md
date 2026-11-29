# Setup reference

Read this only when the steps in `SKILL.md` §10 are not enough.

## What a runtime is

Two OpenAI components (three files) must exist on disk:

| Component | Where it lives inside a runtime tree |
|---|---|
| `SkyComputerUseService` | `Codex Computer Use.app/` |
| `node_repl` + `node` | `bin/` |

## Where the tool looks

In one place: `~/.codex-computer-use/vendor/macos`. `"$CUA" --vendor` shows whether a usable
runtime is there. It is found no matter where the tool itself lives, so a copied skill
folder and the app share one runtime.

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
"$CUA" --restore-vendor              # swap back the runtime the last replacement set aside
```

The feed keeps recent builds only. Once the verified build is gone from it, `--fetch-vendor`
says so and stops; `latest` or a version from `--vendor-list` then installs a build this
project has not been tested with. A replaced runtime is kept next to the new one as
`vendor/macos.previous`, so `--restore-vendor` undoes an update that does not work (run it
again to redo it). Replacing the runtime in use stops the CLI daemon and the service; the
next call starts the new one. Replace or restore a runtime only when the user asks.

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
"$CUA" --preflight        # check every component and the signed connection; leaves nothing running
"$CUA" --status           # live bridge and service state
"$CUA" --vendor           # every runtime location probed, and which one won
"$CUA" --install-agent    # (re)install the LaunchAgent that runs the service
"$CUA" --remove-agent     # undo that (stops the CLI daemon too)
"$CUA" --stop-daemon      # end the CLI daemon now
```

`"$CUA" --manage paths|status|policy-get|policy-set|approvals|approval-revoke|vendor|vendor-feed`
is the interface of CUA Console, the user's app for editing the policy and the approvals
(built from `app/` in the repository with `tools/build-app.sh`). It prints JSON;
`policy-set` checks a policy by the rules the server starts by before writing it. An agent
has no business calling the two that write. `vendor` reports the runtime in use and
`vendor-feed` lists what the feed offers (a network read).

Everything this program keeps is in one folder, `~/.codex-computer-use/`: `policy.json`,
`approvals.json` (what is allowed for a while), `audit.jsonl`, `screenshots/`, its logs, and
the runtime under `vendor/`. `CUA_MCP_STATE_DIR` names another folder for the state (the runtime stays put).

The app carries this whole skill folder, engine included, and runs that copy. In `ask` mode
the engine has the app draw the approval dialog (`CUAConsole --approve`) and falls back to
a system dialog when the app is missing or does not answer; `--status` names which one
under `approvalDialog`.

The service exits when its last client disconnects (one nobody ever connected to exits by
itself after about five minutes). Over MCP it stays up for the whole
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

## Environment variables

| Variable | Effect | Default |
|---|---|---|
| `CUA_MCP_STATE_DIR` / `CUA_MCP_POLICY` | State folder / policy file | `~/.codex-computer-use` |
| `CUA_DAEMON_IDLE` | Idle seconds before the CLI daemon exits; `0` turns it off | `600` |
| `CUA_SHIM_DEBUG` / `CUA_SHIM_TRACE` | The stand-in's method log / trace file | off / on |
| `CODEX_HOME` | Codex home | `~/.codex` |
| `CODEX_APP_PATH` / `CUA_SHIM_DIR` | The Codex.app `--install-vendor` copies from / a folder with your own `codex` wrapper | detected / generated |

## Registering the MCP server

To register the MCP server in Claude Code for every project (this edits the user's
Claude configuration, so ask first):

```bash
claude mcp add --scope user codex-computer-use -- "$CUA"
```
