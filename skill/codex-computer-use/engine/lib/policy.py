"""Local authorisation layer.

Codex gates every app behind two things: a service-side policy decision
(`ComputerUseIPCAppPolicyRequest`, which reflects org/OS policy) and a
host-driven approval prompt delivered through Codex's own elicitation API.
We replace the second half, because a generic MCP host does not have
`nodeRepl.createElicitation`.

Resolution order for every app-scoped tool call:

  1. service policy  -> "forbidden"/"denied" is always fatal
     (and so is the console app, where this policy is edited)
  2. local deny list -> fatal
  3. local allow list, or a temporary approval still in force -> allow
  4. mode "open" -> allow
  5. mode "ask"  -> ask the user in a dialog on screen (lib/dialog.py).
     "Always allow" writes the app onto the allow list; "allow for N" is remembered
     in approvals.json until it runs out
  6. mode "allowlist" (default) -> refuse with instructions

Browser tools are judged per site instead, against the policy's `browser` section
(see the end of this module).
"""

import time

from . import config, dialog

POLICY_REQUEST = "ComputerUseIPCAppPolicyRequest"
BROWSER_TARGET = "browser"


class Denied(Exception):
    """Raised when an app must not be driven."""


def resolve_target(request, app, timeout=60.0):
    """Ask the service about an app: identity, path, risk, policy decision.

    `request(type, payload, timeout=)` sends one request and returns its reply.
    """
    reply = request(POLICY_REQUEST, {"app": app}, timeout=timeout)
    if not reply.get("ok"):
        raise Denied("Computer Use service could not resolve app %r: %s"
                     % (app, reply.get("error") or reply))
    result = reply.get("result")
    if not isinstance(result, dict) or not isinstance(result.get("target"), dict):
        raise Denied("Computer Use service returned no target for app %r" % app)
    target = result["target"]
    decision = str(result.get("decision") or "").lower()
    if decision == "denied":
        raise Denied("Computer Use is blocked from using %r by your organization's policy."
                     % target.get("bundleIdentifier"))
    if decision == "forbidden":
        raise Denied("Computer Use is not allowed to use %r for safety reasons."
                     % target.get("bundleIdentifier"))
    return {
        "bundle_id": target.get("bundleIdentifier") or "",
        "display_name": target.get("displayName") or app,
        "app_path": target.get("appPath") or None,
        "risk": target.get("risk"),
        "warning": target.get("warningSubtitle"),
        "decision": decision or "allowed",
    }


def _matches(entries, target, app):
    keys = {target["bundle_id"].lower(), target["display_name"].lower(), str(app).lower()}
    for entry in entries:
        if entry.lower() in keys:
            return True
    return False


def authorize(policy, target, app):
    """Return the app identifier that should be handed to the service."""
    _refuse_while_prompting()
    bundle = target["bundle_id"] or str(app)
    grant = target["app_path"] or bundle
    if config.CONSOLE_BUNDLE_ID in (bundle.lower(), str(app).lower()):
        raise Denied("%s is where the user edits what Computer Use may do, so Computer Use "
                     "never drives it. No policy or approval changes that."
                     % target["display_name"])
    if _matches(policy["deny"], target, app):
        raise Denied("%s is on the local deny list (%s)." % (target["display_name"],
                                                            config.policy_path()))
    if _preapproved(policy, target, app, bundle) or policy["mode"] == "open":
        return grant
    if policy["mode"] == "ask":
        subject = {"kind": "app", "name": target["display_name"], "id": bundle,
                   "path": target["app_path"], "warning": target.get("warning"),
                   "risk": target.get("risk")}
        _ask(policy, subject, "use %s" % target["display_name"], bundle)
        return grant
    raise Denied(_refusal(target, bundle))


def _preapproved(policy, target, app, bundle):
    """On the local allow list, or approved earlier and still in force."""
    return _matches(policy["allow"], target, app) or (bool(bundle) and _remembered(policy, bundle))


def _remembered(policy, key, approvals=None):
    """Approved for good or for a while that has not run out, here or in approvals.json."""
    approvals = config.load_approvals() if approvals is None else approvals
    grants = (policy.get("_session_approvals", {}).get(key), approvals.get(key))
    return any(config.approval_active(grant) for grant in grants)


def _refuse_while_prompting():
    """Nothing runs while an approval dialog is open, so nothing can click it."""
    if dialog.pending():
        raise Denied("An approval dialog is waiting for the user; nothing runs until it is "
                     "answered. Wait for the user instead of retrying.")


def _ask(policy, subject, what, key):
    """Ask the user. "Allow for N" holds until it runs out; "always" puts the app or
    the site on the list it belongs to, as if the user had written it there.

    A temporary answer is kept in memory and, unless `persist` is off, in
    approvals.json, so every later process (each CLI call is one) honours it too.
    An "always" that cannot be written on a list (`persist` is off, or the policy
    file cannot be changed) lasts as long as this process.
    """
    rules = policy["approvals"]
    answer = dialog.ask(subject, timeout=rules["timeout"], minutes=rules["temporary_minutes"])
    config.audit(policy, {"event": "approval", "target": key, "answer": answer})
    if answer not in (dialog.TEMPORARY, dialog.ALWAYS):
        raise Denied(_not_approved(answer, what, rules["timeout"]))
    held = policy.setdefault("_session_approvals", {})
    if answer == dialog.ALWAYS:
        if not (rules["persist"] and _allow_for_good(policy, subject, key)):
            held[key] = "accepted"
        return
    held[key] = {"until": int(time.time() + rules["temporary_minutes"] * 60)}
    if rules["persist"]:
        config.save_approval(key, held[key])


def _allow_for_good(policy, subject, key):
    """Put what the user always allows on its list in the policy file: `allow` for an
    app, `browser.read` or `browser.write` for a site. False when the file cannot be
    changed; the answer then holds for this process only.
    """
    place = _list_for(key)
    if not place or not _write_on_list(policy, key, place):
        return False
    # This process goes by the policy it holds, so the entry goes in there as well.
    section, name, entry = place
    entries = (policy[section] if section else policy)[name]
    if entry.lower() not in (held.lower() for held in entries):
        entries.append(entry)
    return True


def _list_for(key):
    """(section, list, entry) on the policy's lists for what an approval key names."""
    if not key.startswith("browser:"):
        return None, "allow", key
    level, _, host = key[len("browser:"):].partition(":")
    if level not in BROWSER_VERBS or not host or "*" in host:
        return None
    return "browser", level, host


def _write_on_list(policy, key, place):
    section, name, entry = place
    try:
        config.add_to_policy(name, entry, section)
    except (SystemExit, OSError):
        return False
    config.audit(policy, {"event": "allow_listed", "target": key,
                          "list": "%s.%s" % (section, name) if section else name})
    return True


def _not_approved(answer, what, timeout):
    if answer == dialog.TIMEOUT:
        return "Nobody answered the approval dialog within %ds, so Computer Use may not %s." % (
            timeout, what)
    if answer == dialog.UNAVAILABLE:
        return ("Computer Use could not show an approval dialog here, so it may not %s. "
                "Add it to the allow lists in %s instead." % (what, config.policy_path()))
    return "The user did not approve Computer Use to %s." % what


def _refusal(target, bundle):
    return ("Computer Use is in allowlist mode and %s (%s) is not allowed.\n"
            "  Add %r to \"allow\" in %s, or switch \"mode\" to \"ask\" to be asked each time."
            % (target["display_name"], bundle, bundle, config.policy_path()))


# --------------------------------------------------------------------------
# browser: per-site read/write access
#
# The service knows nothing about browsers, so the local policy is the only gate.
# Its `browser` section lists hosts: "read" lets the tools read page text, "write"
# also lets them claim a tab, click and navigate, "deny" always wins. A pattern
# covers the host and its subdomains (`github.com` covers `gist.github.com`); `*`
# covers every site. `"browser"` in the top-level `deny` switches the tools off.
# --------------------------------------------------------------------------

BROWSER_VERBS = {"read": "read pages on", "write": "click and navigate on"}


def url_host(url):
    """Host of the http(s) page Chromium would load; "" for anything else."""
    return config.url_host(url)


def _normalise_observed_host(host):
    name = host.strip().lower()
    if name.startswith("[") and name.endswith("]"):
        name = name[1:-1]
    return name.rstrip(".")


def denied_hosts(policy, hosts):
    """Of the hosts a browser window is showing, the ones on the browser deny list.

    `hosts` is what the service reports with an app's state (`observedHostnames`):
    the page in the front tab and every frame in it. Anything else gives [].
    """
    deny = policy["browser"]["deny"]
    if not deny or not isinstance(hosts, list):
        return []
    seen = {_normalise_observed_host(host) for host in hosts if isinstance(host, str)}
    return sorted(host for host in seen if _host_matches(deny, host))


def _host_matches(patterns, host):
    if not host:
        return False
    for pattern in patterns:
        if pattern == "*":
            return True
        base = pattern[2:] if pattern.startswith("*.") else pattern
        if host == base or host.endswith("." + base):
            return True
    return False


def browser_enabled(policy):
    """False when the top-level deny list switches the browser tools off."""
    return not any(entry.lower() == BROWSER_TARGET for entry in policy["deny"])


def require_browser(policy):
    """Raise Denied when the top-level deny list switches the browser tools off."""
    if not browser_enabled(policy):
        raise Denied("The browser is on the local deny list (%s)." % config.policy_path())


def browser_allowed(policy, level, host, approvals=None):
    """True (allowed), False (denied) or None (undecided: ask, or refuse), no prompt."""
    rules = policy["browser"]
    if "*" in rules["deny"] or _host_matches(rules["deny"], host):
        return False
    if "*" in host:
        return None
    granted = rules["write"] + (rules["read"] if level == "read" else [])
    approvals = config.load_approvals() if approvals is None else approvals
    levels = ("write",) if level == "write" else ("write", "read")
    remembered = any(_remembered(policy, _approval_key(name, host), approvals) for name in levels)
    if _host_matches(granted, host) or (host and remembered) or policy["mode"] == "open":
        return True
    return None


def authorize_browser(policy, level, url):
    """Check one `level` ("read" or "write") operation on the page at `url`; return its host."""
    _refuse_while_prompting()
    require_browser(policy)
    host = url_host(url)
    verdict = browser_allowed(policy, level, host)
    if verdict is False:
        raise Denied("%s is on the browser deny list (%s)." % (host, config.policy_path()))
    if "*" in host:
        raise Denied("Browser access is not allowed: a page whose host contains '*' cannot be "
                     "approved or driven.")
    if verdict:
        return host
    if policy["mode"] == "ask" and host:
        what = "%s %s" % (BROWSER_VERBS[level], host)
        _ask(policy, {"kind": level, "host": host}, what, _approval_key(level, host))
        return host
    raise Denied(_browser_refusal(level, host))


def readable_tabs(policy, tabs):
    """(tabs whose page may be read without asking, how many others were left out)."""
    if not browser_enabled(policy):
        return [], len(tabs)
    approvals = config.load_approvals()
    shown = [tab for tab in tabs
             if browser_allowed(policy, "read", url_host(tab.get("url")), approvals)]
    return shown, len(tabs) - len(shown)


def _approval_key(level, host):
    return "browser:%s:%s" % (level, host)


def _browser_refusal(level, host):
    path = config.policy_path()
    if not host:
        return ("Browser access to this tab is not allowed: it is not an http(s) page, "
                "so only \"mode\": \"open\" in %s permits it." % path)
    return ("Browser access is not allowed: %s is not on the browser %s list.\n"
            "  Add %r to \"browser\" -> \"%s\" in %s, or switch \"mode\" to \"ask\" to be "
            "asked each time." % (host, level, host, level, path))


def screenshot_mode(policy, target):
    if _matches(policy.get("screen_deny") or [], target, target["bundle_id"]):
        return "off"
    return policy.get("screenshots", "image")
