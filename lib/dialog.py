"""Native macOS approval dialog for the local policy's "ask" mode.

MCP elicitation only reaches the user in clients that implement it, and a CLI call has
no client at all; a system dialog works either way. It runs in `osascript`, its default
button is "Deny" (a stray Return or Esc never approves), and it gives up into a refusal
after a timeout. While it is open a lock file makes every cua.py process refuse to act,
so an agent cannot use these tools to click its own approval.
"""

import contextlib
import json
import os
import subprocess
import time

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
                   "「始终允许」会一直记住。弹窗期间所有操作都会暂停。"),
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
                   "sessions included); \"Always allow\" is kept for good. Nothing runs "
                   "while this is open."),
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


def ask(text, timeout=120, minutes=30):
    """DENY, TEMPORARY, ALWAYS, TIMEOUT or UNAVAILABLE, from a system dialog."""
    labels = buttons(minutes)
    argv = ["osascript"]
    for line in SCRIPT:
        argv += ["-e", line]
    argv += [text, TEXTS[language()]["title"]] + list(labels) + [str(int(timeout))]
    with _pending(timeout):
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
