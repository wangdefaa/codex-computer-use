"""Prerequisite guard: make the Computer Use service reachable and *usable*.

Three verified facts drive this module:

1. `SkyComputerUseService` spawns `codex app-server --listen stdio://` and
   resolves the binary from **its own PATH**. With no resolvable `codex`, that
   child dies instantly and every request that needs it fails with

       -10005 Computer Use server error -10005:
       codex app-server exited before returning a response

   `ping` keeps working, which is why the failure looks mysterious.

2. How the service is *launched* decides whether it has permissions. Launched by
   launchd it is its own TCC "responsible process" and Accessibility / Screen
   Recording resolve to `com.openai.sky.CUAService`. Launched as a child of an
   arbitrary process, TCC resolves to that host instead and UI calls fail with
   "Computer Use permissions are not granted".

3. `open --env` does not propagate a PATH into the service (confirmed by putting
   a logging shim on PATH and observing that it was never invoked), and neither
   does `launchctl setenv`. A LaunchAgent with `EnvironmentVariables` does.

So: a small LaunchAgent, started on demand, gives the service both the right
identity and the right PATH — and the Codex desktop app becomes unnecessary.
"""

import os
import plistlib
import shlex
import shutil
import socket
import subprocess
import sys
import time

from . import config, vendor_fetch

AGENT_LABEL = "com.codex-computer-use.bridge"
# Labels used before the project dropped "-mcp" from its name. An upgrade must not
# leave a second agent behind, so installing or removing the agent retires these.
LEGACY_AGENT_LABELS = ("com.codex-computer-use-mcp.bridge",)


def _quiet(*_):
    pass


# --------------------------------------------------------------------------
# socket probing
# --------------------------------------------------------------------------

def socket_connectable(path=None, timeout=1.0):
    path = path or config.socket_path()
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(path)
        return True
    except OSError:
        return False
    finally:
        sock.close()


# When, after a start was asked for, launchd is asked whether it acted on it (seconds
# into the wait). A started service listens within a third of a second, so a normal
# start never gets to the first look; the second is for a start that came to nothing.
START_CHECKS_S = (0.5, 2.0)


def wait_for_socket(deadline_s, asked=False, log=None):
    """Poll until the socket accepts a connection. Short steps: a started service
    listens within a third of a second, and every CLI call waits here.

    `asked` says a start was just asked for. launchd answers a kickstart for a job it
    still counts as running by doing nothing, and it counts one as running until it has
    taken note of the exit: a call that follows another closely can land in between.
    The job is then "not running" with no start scheduled, and nothing would come up
    before the grace runs out, so launchd is asked again.
    """
    started = time.time()
    checks = list(START_CHECKS_S) if asked else []
    while time.time() - started < deadline_s:
        if socket_connectable():
            return True
        if checks and time.time() - started >= checks[0]:
            checks.pop(0)
            if agent_state() == "not running":
                (log or _quiet)("launchd did not act on the start; asking again")
                kickstart_agent()
        time.sleep(0.05)
    return False


# --------------------------------------------------------------------------
# process identity
# --------------------------------------------------------------------------

# The stand-in for `codex app-server`, run as a script by the generated wrapper.
SHIM_ENTRY_SOURCE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                 "appserver_shim.py")


def shim_entry():
    """argv prefix the generated `codex` wrapper should exec: the stand-in itself,
    which accepts `app-server --listen …`."""
    if os.path.isfile(SHIM_ENTRY_SOURCE):
        return [sys.executable or "python3", SHIM_ENTRY_SOURCE]
    return None


def fetch_entry():
    """How the user should invoke this tool, for use inside hints."""
    return shlex.quote(config.ENTRY)


def fetch_vendor_hint():
    """The remedy to show when no runtime is installed.

    Point at the exact commands instead of leaving the user to read the README.
    """
    entry = fetch_entry()
    return ("No runtime is installed.\n"
            "  Download one from OpenAI's distribution feed:\n"
            "    %s --fetch-vendor\n"
            "  or copy it from an installed Codex app:\n"
            "    %s --install-vendor" % (entry, entry))


def shim_dir(log=None):
    """Directory holding an executable `codex` to put on the service's PATH.

    The wrapper is generated next to our state so the project ships no launcher
    of its own: `SkyComputerUseService` finds `codex` on PATH and gets the shim.
    """
    override = os.environ.get("CUA_SHIM_DIR")
    if override and os.path.isfile(os.path.join(override, "codex")):
        return override
    entry = shim_entry()
    if not entry:
        return None
    out = os.path.join(config.state_dir(), "bin")
    body = ("#!/bin/bash\n"
            "# Generated by codex-computer-use: gives SkyComputerUseService a\n"
            "# `codex` that speaks the app-server protocol it expects. Do not edit.\n"
            "exec %s \"$@\"\n" % " ".join(shlex.quote(part) for part in entry))
    try:
        _write_script(os.path.join(out, "codex"), body, log or _quiet)
        return out
    except OSError as exc:
        (log or _quiet)("could not generate a codex wrapper: %s" % exc)
        return None


def _write_script(path, body, log):
    """Write an executable script, touching the file only when it changed."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            if fh.read() == body:
                return
    except OSError:
        pass
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(body)
    os.chmod(path, 0o755)
    log("generated %s" % path)


def _launchctl_names():
    try:
        return subprocess.run(
            ["launchctl", "print", _domain()],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20,
        ).stdout.decode("utf-8", "replace")
    except Exception:
        return ""


def codex_app_running():
    """True when the Codex desktop app appears in the user's launchd domain."""
    names = _launchctl_names()
    if "application.%s." % config.CODEX_BUNDLE_ID in names:
        return True
    if "\t%s" % config.CODEX_BUNDLE_ID in names:
        return True
    app = config.codex_app()
    if not app:
        return False
    try:
        return subprocess.run(
            ["pgrep", "-f", os.path.join(app, "Contents", "MacOS")],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10).returncode == 0
    except Exception:
        return False


def service_pids():
    try:
        out = subprocess.run(
            ["pgrep", "-f", "Codex Computer Use.app/Contents/MacOS/SkyComputerUseService"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10).stdout
        return [int(x) for x in out.split()]
    except Exception:
        return []


def service_binary():
    return os.path.join(config.cua_service_app(), "Contents", "MacOS",
                        "SkyComputerUseService")


# The service's PATH after our own entries. Fixed on purpose: taking the caller's
# PATH made the LaunchAgent differ per caller (MCP host vs shell), and every
# difference rewrote the plist and restarted the service.
SERVICE_BASE_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"


def service_env():
    """Environment the service needs: a `codex` on PATH plus CODEX_HOME.

    The generated wrapper's directory goes first, so `SkyComputerUseService` starts
    the stand-in when it looks for `codex app-server`.
    """
    env = dict(os.environ)
    directory = shim_dir()
    env["PATH"] = (os.pathsep.join([directory, SERVICE_BASE_PATH]) if directory
                   else SERVICE_BASE_PATH)
    env.setdefault("CODEX_HOME", config.codex_home())
    return env


# --------------------------------------------------------------------------
# LaunchAgent management
# --------------------------------------------------------------------------

def agent_plist_path(label=AGENT_LABEL):
    return os.path.join(os.path.expanduser("~"), "Library", "LaunchAgents",
                        label + ".plist")


# Environment the service (and the shim it spawns) may need from us.
FORWARDED_ENV = (
    "PATH", "CODEX_HOME",
    "CUA_SHIM_DEBUG",
    "CUA_MCP_STATE_DIR",
)


# Whole seconds launchd keeps between two starts of the service. Its default is 10
# and 1 is the floor: a 0 in the plist is still reported as `minimum runtime = 1`.
SERVICE_THROTTLE_S = 1
# How long a started service gets to open its socket before it is replaced. It
# normally listens within a third of a second.
STARTUP_GRACE_S = 10


def agent_plist_bytes():
    env = service_env()
    forwarded = {key: env[key] for key in FORWARDED_ENV if env.get(key)}
    payload = {
        "Label": AGENT_LABEL,
        "ProgramArguments": [service_binary()],
        "EnvironmentVariables": forwarded,
        "RunAtLoad": False,
        "KeepAlive": False,
        "ProcessType": "Interactive",
        # The service exits with its last client, so every CLI call starts it again.
        # With launchd's default of 10 seconds between starts, `kickstart` blocks for
        # the rest of that window and back-to-back calls take 15-21 seconds each.
        "ThrottleInterval": SERVICE_THROTTLE_S,
    }
    return plistlib.dumps(payload)


def _read_bytes(path):
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except OSError:
        return None


def agent_installed():
    return _read_bytes(agent_plist_path()) == agent_plist_bytes()


def _domain():
    return "gui/%d" % os.getuid()


def _agent_target():
    return "%s/%s" % (_domain(), AGENT_LABEL)


def agent_loaded():
    try:
        return subprocess.run(
            ["launchctl", "print", _agent_target()],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15).returncode == 0
    except Exception:
        return False


def agent_state():
    """launchd's word for the service job ("running", "not running", "spawn scheduled",
    ...), or None when the agent is not loaded or launchd does not say."""
    result = _launchctl("print", _agent_target())
    if result is None or result.returncode != 0:
        return None
    for line in result.stdout.decode("utf-8", "replace").split("\n"):
        if line.startswith("\tstate = "):
            return line[len("\tstate = "):].strip()
    return None


def _launchctl(*args):
    try:
        return subprocess.run(["launchctl"] + list(args),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    except Exception:
        return None


def _launchctl_failure(result, verb):
    """None when a launchctl call succeeded, else why it did not."""
    if result is not None and result.returncode == 0:
        return None
    detail = result.stderr.decode("utf-8", "replace").strip() if result else "launchctl failed"
    return "launchctl %s failed: %s" % (verb, detail)


# --------------------------------------------------------------------------
# vendored runtime installation
# --------------------------------------------------------------------------

def install_vendor(destination=None, log=None, force=False):
    """Copy the runtime into `destination` (default ~/.codex-computer-use/vendor/macos).

    The source is another vendor tree when one exists, else the installed Codex
    app. Copying and verification are vendor_fetch's, so `--install-vendor` and
    `--fetch-vendor` check the same signatures and team identifier. The copy is
    staged and verified before touching `destination` or `<destination>.previous`.
    """
    log = log or _quiet
    destination = os.path.abspath(os.path.expanduser(destination or config.VENDOR_HOME_TREE))
    try:
        vendor_fetch.recover_interrupted(destination, log)
    except OSError as exc:
        return False, "install failed: %s" % exc
    target_app = os.path.join(destination, config.VENDOR_SERVICE_SUBPATH)
    if os.path.isdir(target_app) and not force:
        return False, "%s already exists; pass --force to replace it" % target_app
    origin, service, bin_dir = _install_source(destination)
    missing = _missing_pieces(service, bin_dir)
    if missing:
        return False, ("no usable runtime to copy from (missing: %s).\n"
                       "  Install the Codex desktop app, or download one: %s --fetch-vendor"
                       % (", ".join(missing), fetch_entry()))
    log("installing from %s" % origin)
    staging = None
    try:
        staging = vendor_fetch.stage_tree(service, bin_dir, destination, log)
        ok, report = vendor_fetch.verify_tree(staging, log)
        if not ok:
            return False, "staged copy for %s failed verification: %s" % (
                destination, "; ".join(report["errors"]))
        vendor_fetch.commit_tree(staging, destination, log)
        staging = None
    except Exception as exc:
        return False, "install failed: %s" % exc
    finally:
        if staging:
            shutil.rmtree(staging, ignore_errors=True)
    return True, "%s (signatures valid, team %s)" % (destination, vendor_fetch.EXPECTED_TEAM_ID)


def restore_vendor(destination=None, log=None):
    """Bring back the runtime the last replacement set aside (and set this one aside)."""
    log = log or _quiet
    destination = os.path.abspath(os.path.expanduser(destination or config.VENDOR_HOME_TREE))
    try:
        vendor_fetch.recover_interrupted(destination, log)
    except OSError as exc:
        return False, "restore failed: %s" % exc
    previous = vendor_fetch.previous_tree(destination)
    if not vendor_fetch.tree_complete(previous):
        return False, "no previous runtime is kept at %s" % previous
    try:
        ok, report = vendor_fetch.verify_tree(previous, log)
        if not ok:
            return False, "previous runtime at %s failed verification: %s" % (
                previous, "; ".join(report["errors"]))
        if not vendor_fetch.restore_previous(destination, log):
            return False, "no previous runtime is kept at %s" % previous
    except Exception as exc:
        return False, "restore failed: %s" % exc
    return True, "%s (signatures valid, team %s)" % (destination, vendor_fetch.EXPECTED_TEAM_ID)


def retire_running(log=None):
    """After the runtime on disk changed: stop what still runs the one it replaced.

    The next call starts the new service through launchd. A service that the Codex
    desktop app owns is left alone.
    """
    log = log or _quiet
    if codex_app_running():
        log("the Codex desktop app is running; its Computer Use service is left as it is")
        return False
    return stop_service(log=log)


def install_origin(destination):
    """Where `install_vendor(destination)` would copy from, or None when from nowhere."""
    destination = os.path.abspath(os.path.expanduser(destination))
    origin, service, bin_dir = _install_source(destination)
    return None if _missing_pieces(service, bin_dir) else origin


def _install_source(destination):
    """(origin, service bundle, bin dir) to copy from; the last two may be None."""
    tree = config.vendor_dir(exclude=destination)
    if tree:
        return (tree, os.path.join(tree, config.VENDOR_SERVICE_SUBPATH),
                os.path.join(tree, "bin"))
    node_repl = config.bundled_component(os.path.join("bin", "node_repl"))
    return ("the installed Codex app", config.installed_service_app(),
            os.path.dirname(node_repl) if node_repl else None)


def _missing_pieces(service, bin_dir):
    missing = [] if service and os.path.isdir(service) else ["service bundle"]
    for name in ("node_repl", "node"):
        if not bin_dir or not os.path.isfile(os.path.join(bin_dir, name)):
            missing.append(name)
    return missing


def install_agent(log=None):
    """Write the LaunchAgent plist and (re)load it if anything changed."""
    log = log or _quiet
    _retire_legacy_agents(log)
    path = agent_plist_path()
    desired = agent_plist_bytes()
    changed = _read_bytes(path) != desired
    if changed:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as fh:
                fh.write(desired)
            log("installed LaunchAgent %s" % path)
        except OSError as exc:
            return False, "cannot write %s: %s" % (path, exc)
    if changed or not agent_loaded():
        _launchctl("bootout", _agent_target())
        failure = _launchctl_failure(_launchctl("bootstrap", _domain(), path), "bootstrap")
        if failure:
            return False, failure
    return True, path


def _retire_legacy_agents(log):
    """Unload and delete agents this project installed under an earlier label."""
    for label in LEGACY_AGENT_LABELS:
        path = agent_plist_path(label)
        if not os.path.isfile(path):
            continue
        _launchctl("bootout", "%s/%s" % (_domain(), label))
        try:
            os.remove(path)
            log("retired legacy LaunchAgent %s" % label)
        except OSError as exc:
            log("could not remove legacy LaunchAgent %s: %s" % (path, exc))


def kickstart_agent(kill=False):
    """Start the service through launchd; `kill` replaces an instance that is running.

    Plain `kickstart` is the default on purpose. launchd defers a start that comes
    within the throttle interval of the previous one, and `-k` then kills the very
    instance that deferred start produced, which defers the next one all over again:
    every back-to-back CLI call paid the throttle twice.
    """
    verb = ("kickstart", "-k") if kill else ("kickstart",)
    failure = _launchctl_failure(_launchctl(*(verb + (_agent_target(),))), "kickstart")
    return (False, failure) if failure else (True, "kickstarted")


def uninstall_agent(log=None):
    log = log or _quiet
    _retire_legacy_agents(log)
    _launchctl("bootout", _agent_target())
    path = agent_plist_path()
    if os.path.isfile(path):
        try:
            os.remove(path)
            log("removed %s" % path)
        except OSError as exc:
            return False, "could not remove %s: %s" % (path, exc)
    return True, "LaunchAgent removed"


# --------------------------------------------------------------------------
# service lifecycle
# --------------------------------------------------------------------------

def start_service(log=None):
    """Start the service through launchd so it keeps its own TCC identity."""
    log = log or _quiet
    binary = service_binary()
    if not os.path.isfile(binary):
        return False, ("service binary not found at %s\n  %s"
                       % (binary, fetch_vendor_hint()))
    _log_backend(log)
    ok, detail = install_agent(log=log)
    if ok:
        ok, detail = kickstart_agent()
        if ok:
            return True, "launched via LaunchAgent %s" % AGENT_LABEL
    log(detail)
    return _spawn_directly(binary, log)


def _log_backend(log):
    log("app-server: bundled stand-in (%s/codex)" % shim_dir(log=log))


def _spawn_directly(binary, log):
    """Last resort: spawn the service ourselves.

    The app-server will work, but UI actions will be refused because TCC then
    attributes permissions to this host.
    """
    log_path = os.path.join(config.state_dir(), "service.log")
    try:
        with open(log_path, "ab") as fh:
            subprocess.Popen([binary], env=service_env(), cwd="/",
                             stdout=fh, stderr=fh, stdin=subprocess.DEVNULL,
                             start_new_session=True)
    except Exception as exc:
        return False, "could not launch %s: %s" % (binary, exc)
    log("warning: fell back to launching the service directly; Accessibility "
        "and Screen Recording may be attributed to this MCP host instead of "
        "the service")
    return True, "launched directly (degraded permissions)"


def stop_service(log=None):
    """Terminate every Computer Use service instance."""
    log = log or _quiet
    pids = service_pids()
    if not pids:
        return False
    log("stopping Computer Use service (pids: %s)" % ", ".join(str(p) for p in pids))
    for pid in pids:
        try:
            os.kill(pid, 15)
        except OSError:
            pass
    deadline = time.time() + 6
    while time.time() < deadline:
        if not service_pids():
            break
        time.sleep(0.3)
    for pid in service_pids():
        try:
            os.kill(pid, 9)
        except OSError:
            pass
    time.sleep(0.5)
    return True


def ensure_socket(log=None, wait_s=45):
    """Make sure something is listening on computeruse.sock."""
    log = log or _quiet
    if socket_connectable():
        return True, "socket already reachable"
    ok, detail = start_service(log=log)
    if not ok:
        return False, detail
    grace = min(wait_s, STARTUP_GRACE_S)
    if wait_for_socket(grace, asked=True, log=log):
        return True, detail
    if wait_s > grace:
        # Running but deaf, which a plain kickstart leaves alone: replace it. This
        # fails harmlessly when launchd is not the one running the service.
        log("the service has not opened its socket after %ds; restarting it" % grace)
        kickstart_agent(kill=True)
        if wait_for_socket(wait_s - grace):
            return True, detail
    return False, (
        "socket %s did not accept a connection within %ds.\n"
        "  - Is the runtime installed? %s\n"
        "  - Service output: %s"
        % (config.socket_path(), wait_s, config.cua_service_app(),
           os.path.join(config.state_dir(), "service.log"))
    )


def restart_service(log=None, wait_s=40):
    """Stop the service and bring it back through launchd.

    The Codex desktop app is left alone: if it owns the service we must not pull
    the rug out from under a running Codex session.
    """
    log = log or _quiet
    if codex_app_running():
        return False, ("the Codex desktop app is running and owns the Computer Use "
                       "service; refusing to restart it")
    stop_service(log=log)
    return ensure_socket(log=log, wait_s=wait_s)


# --------------------------------------------------------------------------
# diagnostics
# --------------------------------------------------------------------------

def preflight(log=None, wait_s=45):
    log = log or _quiet
    node_repl, repl_env = _require_node_repl()
    if not config.vendor_dir():
        log(fetch_vendor_hint())
    ok, detail = ensure_socket(log=log, wait_s=wait_s)
    if not ok:
        raise SystemExit("codex-computer-use: %s" % detail)
    return {
        "node_repl": node_repl,
        "node_repl_env": repl_env,
        "service": detail,
        "socket": config.socket_path(),
        "service_pids": service_pids(),
        "appserver_shim": shim_dir() or "(unavailable)",
        "vendor": config.vendor_dir() or "(none)",
        "codex_app": config.codex_app() or "(not found)",
        "codex_app_running": codex_app_running(),
        "launch_agent": agent_plist_path() if agent_installed() else "(not installed)",
        "cua_app": config.cua_service_app(),
    }


def _require_node_repl():
    node_repl, repl_env = config.node_repl_command()
    if node_repl and os.path.isfile(node_repl):
        return node_repl, repl_env
    raise SystemExit(
        "codex-computer-use: the runtime (the signed `node_repl`) is not installed.\n"
        "  Download it:               %s --fetch-vendor\n"
        "  or copy it from Codex.app: %s --install-vendor" % (fetch_entry(), fetch_entry())
    )
