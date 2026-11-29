"""Native macOS approval dialog for the local policy's "ask" mode.

A dialog on the screen reaches the user whichever way the tool was called, through
an MCP client or from the command line. CUA Console draws it when
that app is installed: it can show the target's icon and count the time down. Without
the app, or when the app cannot ask, `osascript` shows a plain system dialog instead.

Who draws the dialog changes nothing about the rules, which stay in this process: the
default button is "Deny" (a stray Return or Esc never approves), no answer in time is
a refusal, and while the dialog is open a lock file makes every cua.py process refuse
to act, so an agent cannot use these tools to click its own approval.
"""

import contextlib
import json
import os
import subprocess
import time

from . import config

DENY, TEMPORARY, ALWAYS, TIMEOUT, UNAVAILABLE = (
    "deny", "temporary", "always", "timeout", "unavailable")

# Per user, and independent of CUA_MCP_STATE_DIR, so every cua.py process sees it.
LOCK_PATH = os.path.join(os.path.expanduser("~"), "Library", "Caches", "codex-computer-use",
                         "approval.lock")

TEXTS = {
    "zh": {
        "title": "Codex Computer Use 授权",
        "buttons": ("拒绝", "允许 %s", "始终允许"),
        "minutes": ("%d 分钟", "%d 分钟"),
        "hours": ("%d 小时", "%d 小时"),
        "app": "AI 想通过 Computer Use 操作「%(name)s」（%(id)s）。",
        "read": "AI 想读取网站 %(host)s 的页面内容。",
        "write": "AI 想在网站 %(host)s 上点击、跳转或占用标签页（也包括读取页面）。",
        "risk": "风险等级：%s",
        "footer": ("「允许 %s」期间不再询问这一项（命令行调用和其他会话也算）；"
                   "「始终允许」会把它写进允许名单。弹窗期间所有操作都会暂停。"),
    },
    "en": {
        "title": "Codex Computer Use approval",
        "buttons": ("Deny", "Allow for %s", "Always allow"),
        "minutes": ("%d minute", "%d minutes"),
        "hours": ("%d hour", "%d hours"),
        "app": "An AI agent wants to control \"%(name)s\" (%(id)s) through Computer Use.",
        "read": "An AI agent wants to read pages on %(host)s.",
        "write": ("An AI agent wants to click, navigate or hold tabs on %(host)s "
                  "(reading pages included)."),
        "risk": "Risk level: %s",
        "footer": ("\"Allow for %s\" stops the asking for that long (CLI calls and other "
                   "sessions included); \"Always allow\" puts it on the allow list. "
                   "Nothing runs while this is open."),
    },
}

# argv: message, title, deny, allow once, always allow, seconds before giving up.
SCRIPT = (
    "on run argv",
    "activate",
    "set reply to display dialog (item 1 of argv) with title (item 2 of argv)"
    " buttons {item 3 of argv, item 4 of argv, item 5 of argv}"
    " default button 1 cancel button 1 with icon caution"
    " giving up after ((item 6 of argv) as integer)",
    "if gave up of reply then return \"gave-up\"",
    "return button returned of reply",
    "end run",
)

_language = None


def language():
    """Return "zh" when the macOS UI language is Chinese, else "en" (read once)."""
    global _language
    if _language is None:
        try:
            out = subprocess.run(["defaults", "read", "-g", "AppleLanguages"],
                                 capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            out = ""
        first = next((ln.strip(' ",') for ln in out.splitlines() if ln.strip(' ",()')), "")
        _language = "zh" if first.lower().startswith("zh") else "en"
    return _language


def duration(minutes):
    """"30 分钟" / "2 hours": whole hours when they divide evenly."""
    words = TEXTS[language()]
    count, unit = (minutes // 60, "hours") if minutes % 60 == 0 else (minutes, "minutes")
    return words[unit][count != 1] % count


def buttons(minutes):
    deny, temporary, always = TEXTS[language()]["buttons"]
    return deny, temporary % duration(minutes), always


def message(subject, minutes=30):
    """Dialog text for a subject: {"kind": "app", "name", "id", "warning", "risk"} or
    {"kind": "read" | "write", "host"}."""
    words = TEXTS[language()]
    lines = [words[subject["kind"]] % subject]
    if subject.get("warning"):
        lines.append(str(subject["warning"]))
    if subject.get("risk"):
        lines.append(words["risk"] % subject["risk"])
    return "\n".join(lines + ["", words["footer"] % duration(minutes)])


def ask(subject, timeout=120, minutes=30):
    """DENY, TEMPORARY, ALWAYS, TIMEOUT or UNAVAILABLE, from a dialog on the screen.

    `subject` is what message() takes; an app may also carry "path", for its icon.
    """
    with _pending(timeout):
        answer = console_answer(console_helper(), subject, timeout, minutes)
        if answer is None:
            answer = _system_dialog(message(subject, minutes), timeout, minutes)
    return answer


def _system_dialog(text, timeout, minutes):
    labels = buttons(minutes)
    argv = ["osascript"]
    for line in SCRIPT:
        argv += ["-e", line]
    argv += [text, TEXTS[language()]["title"]] + list(labels) + [str(int(timeout))]
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout + 30)
    except (OSError, subprocess.SubprocessError):
        return UNAVAILABLE
    return _answer(done.returncode, done.stdout, done.stderr, labels)


def _answer(code, out, err, labels):
    if code != 0:
        # -128 is "User canceled": the Deny button doubles as the cancel button.
        return DENY if "-128" in (err or "") else UNAVAILABLE
    reply = (out or "").strip()
    if reply == "gave-up":
        return TIMEOUT
    return {labels[1]: TEMPORARY, labels[2]: ALWAYS}.get(reply, DENY)


# --------------------------------------------------------------------------
# the dialog drawn by CUA Console
# --------------------------------------------------------------------------

CONSOLE_APP = "CUA Console.app"
# What the app's Info.plist must say under CUAApprovalPrompt before it is asked: an
# older build knows no `--approve` and would open its main window instead.
PROMPT_PROTOCOL = 1
# How long the app may take beyond the dialog's own timeout before it is given up on.
PROMPT_GRACE_S = 20


def console_helper():
    """The executable of a CUA Console that can ask, or None.

    The copy this program was started from comes first (the app carries its own
    cua.py), then the two places an app is installed to.
    """
    for bundle in _console_bundles():
        info = config.bundle_info(bundle)
        if (info.get("CFBundleIdentifier") != config.CONSOLE_BUNDLE_ID
                or info.get("CUAApprovalPrompt") != PROMPT_PROTOCOL):
            continue
        binary = os.path.join(bundle, "Contents", "MacOS",
                              str(info.get("CFBundleExecutable") or ""))
        if os.path.isfile(binary) and os.access(binary, os.X_OK):
            return binary
    return None


def _console_bundles():
    found = []
    path = os.path.realpath(os.path.abspath(__file__))
    while len(path) > 1:
        if path.endswith(".app"):
            found.append(path)
            break
        path = os.path.dirname(path)
    for folder in (os.path.join(os.path.expanduser("~"), "Applications"), "/Applications"):
        candidate = os.path.join(folder, CONSOLE_APP)
        if candidate not in found:
            found.append(candidate)
    return found


def console_answer(binary, subject, timeout=120, minutes=30):
    """What the user told CUA Console's dialog, or None when it could not ask.

    None sends the question to the system dialog. Anything the app says other than
    one of the four answers counts as not having asked; so does a failure to start.
    Only when it stays past its own timeout is that taken as nobody answering,
    because the dialog was on the screen all that time.
    """
    if not binary:
        return None
    request = dict(subject, timeout=int(timeout), minutes=int(minutes), language=language())
    try:
        done = subprocess.run([binary, "--approve"], input=json.dumps(request),
                              capture_output=True, text=True,
                              timeout=timeout + PROMPT_GRACE_S)
    except subprocess.TimeoutExpired:
        return TIMEOUT
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    try:
        answer = json.loads(done.stdout.strip().splitlines()[-1])["answer"]
    except (ValueError, IndexError, KeyError, TypeError):
        return None
    return answer if answer in (DENY, TEMPORARY, ALWAYS, TIMEOUT) else None


@contextlib.contextmanager
def _pending(timeout):
    os.makedirs(os.path.dirname(LOCK_PATH), exist_ok=True)
    with open(LOCK_PATH, "w", encoding="utf-8") as fh:
        json.dump({"pid": os.getpid(), "until": time.time() + timeout + 60}, fh)
    try:
        yield
    finally:
        try:
            os.remove(LOCK_PATH)
        except OSError:
            pass


def pending():
    """True while another live process is showing an approval dialog."""
    try:
        with open(LOCK_PATH, "r", encoding="utf-8") as fh:
            lock = json.load(fh)
        pid, until = int(lock["pid"]), float(lock["until"])
    except (OSError, ValueError, KeyError, TypeError):
        return False
    if pid == os.getpid() or time.time() > until:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True  # alive, but owned by someone else
    return True
