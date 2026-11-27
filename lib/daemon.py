"""A resident process for the CLI, so that consecutive `--call`s share one bridge.

The Computer Use service exits when its last client disconnects, and launchd keeps a
second between two starts of it. A CLI call that brings its own bridge therefore pays
for a service start every time: 0.6 s, or 1.6 s back to back. `--call` instead hands
its request to a daemon that keeps the bridge open, starting one when none listens.
The daemon is this same program run with `--daemon`; the policy, the approval dialog
and the audit log run inside it exactly as they do in a one-shot call.

What keeps it from being a way around anything:

- Its socket sits in the state directory with mode 0600, and both ends check through
  LOCAL_PEERCRED that the peer is the same user.
- It only serves a caller whose settings are its own: every variable that changes what
  a call does (state directory, policy file, runtime, app-server backend) goes into a
  digest that must match. Otherwise the caller runs the tool itself.
- It serves one request at a time and turns everyone else away at once. A caller that
  is turned away runs the tool itself, so while the daemon shows an approval dialog
  the approval lock refuses that caller as it refuses any other process.
- Nothing but the bridge outlives a request: the policy file is read again for each
  one, approvals held in memory are dropped, and no browser tab stays claimed. A run
  of calls through the daemon may do what the same calls as separate processes may.
- It leaves after `CUA_DAEMON_IDLE` seconds without a request (600; 0 turns the daemon
  off), and when the program on disk is no longer the one it was started from.
"""

import fcntl
import hashlib
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time

from . import config

SOCKET_NAME = "daemon.sock"
LOCK_NAME = "daemon.lock"
LOG_NAME = "daemon.log"
LOG_MAX_BYTES = 256 * 1024
DEFAULT_IDLE_S = 600
# A request carries at most one pasted text, a reply at most one screenshot path.
MAX_LINE = 64 * 1024 * 1024
START_WAIT_S = 5.0
# Variables that change what a call does. CUA_DAEMON_IDLE only says how long a daemon
# lingers, so a caller with another value is still served.
SETTINGS_PREFIXES = ("CUA_", "CODEX_", "SKY_CUA_", "NODE_REPL_")


class Lost(RuntimeError):
    """The daemon accepted a request and went away before answering it."""


def idle_seconds():
    """How long a daemon waits for the next request; 0 means no daemon at all."""
    raw = (os.environ.get("CUA_DAEMON_IDLE") or "").strip()
    try:
        return max(int(float(raw)), 0) if raw else DEFAULT_IDLE_S
    except ValueError:
        return DEFAULT_IDLE_S


def socket_path():
    return os.path.join(config.state_dir(), SOCKET_NAME)


def program():
    """argv that runs this program: the single-file build, or server.py in a checkout."""
    if config.SELF_PATH:
        return [sys.executable or "python3", config.SELF_PATH]
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return [sys.executable or "python3", os.path.join(root, "server.py")]


def build():
    """Changes whenever the program on disk does: path, size and mtime of its files."""
    main = program()[1]
    files = [main]
    if not config.SELF_PATH:
        lib = os.path.dirname(os.path.abspath(__file__))
        files += sorted(os.path.join(lib, name) for name in os.listdir(lib)
                        if name.endswith((".py", ".js")))
    parts = []
    for path in files:
        try:
            info = os.stat(path)
            parts.append("%s:%d:%d" % (path, info.st_size, info.st_mtime_ns))
        except OSError:
            parts.append(path)
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def settings():
    """A digest of the environment a call depends on. Never the values themselves."""
    relevant = sorted((key, value) for key, value in os.environ.items()
                      if key.startswith(SETTINGS_PREFIXES) and key != "CUA_DAEMON_IDLE")
    return hashlib.sha256(json.dumps(relevant).encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------
# wire: one JSON object per line
# --------------------------------------------------------------------------

def _same_user(conn):
    """True when the process on the other end of a unix socket runs as this user."""
    try:
        # SOL_LOCAL, LOCAL_PEERCRED -> struct xucred {u_int version; uid_t uid; short
        # ngroups; gid_t groups[16];}
        version, uid = struct.unpack_from("II", conn.getsockopt(0, 1, 76))
    except (OSError, struct.error):
        return False
    return version == 0 and uid == os.getuid()


def _send(conn, message):
    try:
        conn.sendall(json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n")
        return True
    except OSError:
        return False


def _receive(reader):
    """The next message, or None when the peer is gone or sent something else."""
    try:
        line = reader.readline(MAX_LINE + 1)
    except OSError:
        return None
    if not line.endswith(b"\n"):
        return None
    try:
        message = json.loads(line.decode("utf-8"))
    except ValueError:
        return None
    return message if isinstance(message, dict) else None


# --------------------------------------------------------------------------
# client side
# --------------------------------------------------------------------------

def _connect():
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        conn.connect(socket_path())
    except OSError:
        conn.close()
        return None
    # The state directory can fall back to a shared temporary directory, where the
    # socket could be somebody else's.
    if not _same_user(conn):
        conn.close()
        return None
    return conn


def _start():
    """Start a daemon and connect to it; None when it does not come up."""
    try:
        log_path = os.path.join(config.state_dir(), LOG_NAME)
        config.roll_over(log_path, LOG_MAX_BYTES)
        with open(log_path, "ab") as log:
            child = subprocess.Popen(program() + ["--daemon"], stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=log, cwd="/",
                                     start_new_session=True)
    except OSError:
        return None
    deadline = time.monotonic() + START_WAIT_S
    while time.monotonic() < deadline:
        conn = _connect()
        if conn is not None:
            return conn
        if child.poll() is not None:
            # It left: either another daemon won the race and is the one to talk to,
            # or it cannot run here (no socket allowed, say) and nobody is listening.
            return _connect()
        time.sleep(0.02)
    return None


def _ask(message, timeout=5.0):
    """Send one message to a running daemon and return its first answer, if any."""
    conn = _connect()
    if conn is None:
        return None
    with conn:
        conn.settimeout(timeout)
        if not _send(conn, message):
            return None
        return _receive(conn.makefile("rb"))


def call(request):
    """Have the daemon serve `request`; None means the caller must do the work itself.

    None covers every case in which nothing has run: the daemon is turned off, cannot
    be reached or started, is busy, or runs under other settings. Once the daemon has
    accepted the request its answer is awaited, however long an approval takes. If it
    dies first, Lost is raised: the tool may have run and must not be run again blindly.
    """
    if not idle_seconds():
        return None
    request = dict(request, settings=settings(), build=build())
    for attempt in (0, 1):
        conn = _connect() or _start()
        if conn is None:
            return None
        with conn:
            reader = conn.makefile("rb")
            first = _receive(reader) if _send(conn, request) else None
            if first is None:
                return None
            if first.get("accepted"):
                reply = _receive(reader)
                if reply is None:
                    raise Lost("the daemon stopped before answering; the action may or may "
                               "not have run. Check with get_app_state before repeating it.")
                return reply
            if first.get("refused") != "stale" or attempt:
                return None
        _wait_until_gone()  # an older build is on its way out; start this one
    return None


def _wait_until_gone(timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        conn = _connect()
        if conn is None:
            return
        conn.close()
        time.sleep(0.05)


def ping():
    """{"pid", "idle"} of the daemon serving this state directory, or None."""
    reply = _ask({"ping": True})
    return reply if reply and "pid" in reply else None


def stop():
    """Ask the daemon to leave. True when one was running and has gone."""
    if not _ask({"stop": True}):
        return False
    _wait_until_gone()
    return True


# --------------------------------------------------------------------------
# daemon side
# --------------------------------------------------------------------------

def _listen():
    path = socket_path()
    try:
        os.unlink(path)
    except OSError:
        pass
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    previous = os.umask(0o177)  # the socket is 0600 from the moment it exists
    try:
        listener.bind(path)
    finally:
        os.umask(previous)
    listener.listen(8)
    listener.settimeout(1.0)
    return listener


class Daemon(object):
    """Accepts connections, serves one request at a time, leaves when idle."""

    def __init__(self, handle, log):
        self.handle = handle          # request -> reply, run for one caller at a time
        self.log = log
        self.idle = idle_seconds()
        self.build = build()
        self.settings = settings()
        self.busy = threading.Lock()
        self.leaving = threading.Event()
        self.last_request = time.monotonic()

    def run(self):
        """Serve until idle or told to leave. Returns a process exit code."""
        if not self.idle:
            self.log("the daemon is turned off (CUA_DAEMON_IDLE=0)")
            return 1
        lock = open(os.path.join(config.state_dir(), LOCK_NAME), "a")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return 0  # another daemon already serves this state directory
        try:
            listener = _listen()
        except OSError as exc:
            self.log("the daemon cannot listen on %s: %s" % (socket_path(), exc))
            return 1
        self.log("daemon listening (pid %d, leaves after %ds idle)" % (os.getpid(), self.idle))
        try:
            while not self._should_leave():
                try:
                    conn, _ = listener.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                threading.Thread(target=self._greet, args=(conn,), daemon=True).start()
        finally:
            listener.close()
            try:
                os.unlink(socket_path())
            except OSError:
                pass
            # Let the request in flight finish its answer, but not hold the exit hostage.
            if self.busy.acquire(timeout=5):
                self.busy.release()
        self.log("daemon leaving")
        return 0

    def _should_leave(self):
        if self.leaving.is_set():
            return True
        idle_for = time.monotonic() - self.last_request
        return not self.busy.locked() and idle_for > self.idle

    def _greet(self, conn):
        """Decide what one connection gets: an answer at once, or a turn at the tools."""
        accepted = False
        try:
            if not _same_user(conn):
                return
            conn.settimeout(10)
            reader = conn.makefile("rb")
            request = _receive(reader)
            if request is None:
                return
            if request.get("ping"):
                _send(conn, {"pid": os.getpid(), "idle": self.idle})
            elif request.get("stop"):
                _send(conn, {"stopping": True})
                self.leaving.set()
            elif request.get("build") != self.build or build() != self.build:
                _send(conn, {"refused": "stale"})
                self.leaving.set()
            elif request.get("settings") != self.settings:
                _send(conn, {"refused": "settings"})
            elif not self.busy.acquire(blocking=False):
                _send(conn, {"refused": "busy"})
            else:
                accepted = True
                self._serve(conn, request)
        finally:
            if not accepted:
                conn.close()

    def _serve(self, conn, request):
        try:
            conn.settimeout(None)
            _send(conn, {"accepted": True})
            try:
                reply = self.handle(request)
            except Exception as exc:
                self.log("daemon request failed: %s" % exc.__class__.__name__)
                reply = {"failed": "Computer Use failed: %s" % exc}
            _send(conn, reply)
        finally:
            self.last_request = time.monotonic()
            self.busy.release()
            conn.close()
