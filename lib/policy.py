"""Local authorisation layer.

Codex gates every app behind two things: a service-side policy decision
(`ComputerUseIPCAppPolicyRequest`, which reflects org/OS policy) and a
host-driven approval prompt delivered through Codex's own elicitation API.
We replace the second half, because a generic MCP host does not have
`nodeRepl.createElicitation`.

Resolution order for every app-scoped tool call:

  1. service policy  -> "forbidden"/"denied" is always fatal
  2. local deny list -> fatal
  3. local allow list, or a remembered approval -> allow
  4. mode "open" -> allow
  5. mode "ask"  -> MCP elicitation if the client supports it, else refuse
  6. mode "allowlist" (default) -> refuse with instructions
"""

from . import config

POLICY_REQUEST = "ComputerUseIPCAppPolicyRequest"


class Denied(Exception):
    """Raised when an app must not be driven."""


def resolve_target(repl, app, timeout=60.0):
    """Ask the service about an app: identity, path, risk, policy decision."""
    reply = repl.request(POLICY_REQUEST, {"app": app}, timeout=timeout)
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


def authorize(policy, target, app, elicitation=None):
    """Return the app identifier that should be handed to the service.

    `elicitation` is a callable(message, schema) -> dict or None, passed only when
    the client can be prompted. It is consulted in "ask" mode alone.
    """
    bundle = target["bundle_id"] or str(app)
    grant = target["app_path"] or bundle
    if _matches(policy["deny"], target, app):
        raise Denied("%s is on the local deny list (%s)." % (target["display_name"],
                                                            config.policy_path()))
    if _preapproved(policy, target, app, bundle) or policy["mode"] == "open":
        return grant
    if policy["mode"] == "ask" and elicitation is not None:
        _ask(policy, elicitation, target, bundle)
        return grant
    raise Denied(_refusal(policy, target, bundle))


def _preapproved(policy, target, app, bundle):
    """On the local allow list, or approved earlier and remembered."""
    return (_matches(policy["allow"], target, app)
            or (bool(bundle) and config.load_approvals().get(bundle) == "accepted"))


def _ask(policy, elicitation, target, bundle):
    accepted, persist = _prompt(elicitation, target)
    if not accepted:
        raise Denied("Computer Use was not approved to use %s." % target["display_name"])
    if persist and policy.get("approvals", {}).get("persist", True) and bundle:
        config.save_approval(bundle, "accepted")


def _refusal(policy, target, bundle):
    if policy["mode"] == "ask":
        return ("Computer Use needs approval for %s, but no approval prompt can be shown here\n"
                "  (CLI calls never can; an MCP client needs elicitation support).\n"
                "  Add %r to \"allow\" in %s, or set \"mode\": \"open\"."
                % (target["display_name"], bundle, config.policy_path()))
    return ("Computer Use is in allowlist mode and %s (%s) is not allowed.\n"
            "  Add %r to \"allow\" in %s, or switch \"mode\" to \"ask\" or \"open\"."
            % (target["display_name"], bundle, bundle, config.policy_path()))


def _prompt(elicitation, target):
    lines = ['Allow Computer Use to use "%s"?' % target["display_name"]]
    if target.get("warning"):
        lines.append(str(target["warning"]))
    if target["risk"]:
        lines.append("Risk level: %s" % target["risk"])
    schema = {
        "type": "object",
        "properties": {
            "approve": {"type": "boolean", "title": "Allow",
                        "description": "Permit Computer Use to drive this app."},
            "remember": {"type": "boolean", "title": "Remember this decision",
                         "description": "Persist the approval for future sessions."},
        },
        "required": ["approve"],
    }
    try:
        result = elicitation("\n".join(lines), schema)
    except Exception:
        return False, False
    if not isinstance(result, dict):
        return False, False
    if str(result.get("action", "")).lower() != "accept":
        return False, False
    content = result.get("content") or {}
    return bool(content.get("approve")), bool(content.get("remember"))


def screenshot_mode(policy, target):
    if _matches(policy.get("screen_deny") or [], target, target["bundle_id"]):
        return "off"
    return policy.get("screenshots", "image")
