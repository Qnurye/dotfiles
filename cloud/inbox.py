import fcntl
import json
import os
import re
import shlex
import tempfile
import time
from pathlib import Path
from urllib.request import Request, urlopen

END_EVENTS = {"StopFailure", "Interrupt", "SessionEnd"}
MUTATIONS = {"Bash", "Edit", "Write", "NotebookEdit", "Agent", "Task"}
PUBLISH = re.compile(
    r"\bgit\b[^\n;|&]*\bpush\b|\bgh\s+(?:pr|issue)\b|\bgh\s+api\b[^\n]*\s(?:-X|--method|-f|-F|--field|--input|--raw-field)"
)
REVOKED = "This branch is closed or owned by another cloud run. Do not write or publish anything. End this run."


class InboxUnavailable(RuntimeError):
    pass


def request(url, session, action, seen):
    if not re.fullmatch(r"https://[a-zA-Z0-9.-]+/v1/session", url):
        raise ValueError("Invalid inbox endpoint")
    body = json.dumps({"session": session, "action": action, "seen": seen}).encode()
    req = Request(
        url,
        body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "cloud-inbox/1.0",
            "Cache-Control": "no-store",
        },
    )
    with urlopen(req, timeout=23 if action == "attach" else 5) as response:
        if response.geturl() != url:
            raise InboxUnavailable("Inbox redirect")
        result = json.loads(response.read(32 * 1024))
    if not isinstance(result, dict):
        raise InboxUnavailable("Invalid reply")
    return result


def save(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as stream:
        json.dump(data, stream)
    Path(stream.name).replace(path)


def deny(message):
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": message,
        }
    }


def context(output, kind, message):
    details = output.setdefault("hookSpecificOutput", {"hookEventName": kind})
    details["additionalContext"] = "\n\n".join(
        filter(None, [details.get("additionalContext"), message])
    )
    return output


def publication_targets(result):
    targets = result.get("targets")
    if not isinstance(targets, list):
        raise InboxUnavailable("Missing publication targets")
    for item in targets:
        if not isinstance(item, dict) or not isinstance(item.get("head"), str):
            raise InboxUnavailable("Invalid target")
        if any(
            type(item.get(k)) is not int or item[k] < 1 for k in ("number", "trigger")
        ):
            raise InboxUnavailable("Invalid target ID")
        if type(item.get("proposal")) is not int or item["proposal"] < 0:
            raise InboxUnavailable("Invalid proposal")
        if not re.fullmatch(r"claude/issue-[1-9]\d*(?:-[1-9]\d*)?", item["head"]):
            raise InboxUnavailable("Invalid branch")
    return [
        {k: item[k] for k in ("number", "trigger", "proposal", "head")}
        for item in targets
    ]


def publication_guard(command, targets, legacy=None):
    if not PUBLISH.search(command):
        return {}
    try:
        args = shlex.split(command)
    except ValueError:
        return deny("Use one plain GitHub or Git command at a time.")
    if args[:2] == ["gh", "api"] and len(args) > 2:
        endpoint = args[2].lstrip("/").split("?")[0].rstrip("/")
        if re.fullmatch(r"repos/[\w.-]+/[\w.-]+/pulls", endpoint):
            if args[3:5] == ["-X", "GET"] and not re.search(r"[\n;&|]", command):
                return {}
            heads = [arg[5:] for arg in args[3:] if arg.startswith("head=")]
            allowed = {
                t["head"]
                for t in targets
                if t["head"] == f"claude/issue-{t['number']}-{t['trigger']}"
            }
            if legacy:
                allowed.add(f"claude/issue-{legacy}")
            if (
                args[3:5] == ["-X", "POST"]
                and len(heads) == 1
                and heads[0] in allowed
                and not any(a.startswith("--input") for a in args)
                and not re.search(r"[\n;&|]", command)
            ):
                return {}
            return deny(
                "Create a PR only for an authorized new task. Use gh api repos/OWNER/REPO/pulls -X POST -f head=BRANCH with the exact eligible head and a body file."
            )
        if re.fullmatch(
            r"repos/[\w.-]+/[\w.-]+/(?:issues|pulls)/\d+/comments(?:/\d+/replies)?",
            endpoint,
        ) and not re.search(r"[\n;&|]", command):
            return {}
    if re.search(
        r"\bgh\s+pr\s+create\b|\bgh\s+api\b[^\n]*?/pulls(?:\s|['\x22])", command
    ):
        return deny(
            "Use a single gh api request with the literal pulls endpoint and an eligible head."
        )
    if re.search(r"\bgit\b[^\n;|&]*\bpush\b", command):
        if legacy is not None:
            suffix = str(legacy) if legacy else r"[1-9]\d*"
            if re.fullmatch(
                r"git push origin HEAD:refs/heads/claude/issue-" + suffix,
                command.strip(),
            ):
                return {}
        if any(
            command.strip() == "git push origin HEAD:refs/heads/" + t["head"]
            for t in targets
        ):
            return {}
        return deny(
            "Only git push origin HEAD:refs/heads/BRANCH to an exact eligible head is permitted. Without a target, reply in the discussion only."
        )
    return {}


def instructions(refs, more, targets, legacy=None):
    clean = []
    for ref in refs:
        if not isinstance(ref, dict) or ref.get("kind") not in {
            "issue",
            "comment",
            "review_comment",
        }:
            raise InboxUnavailable("Invalid reference")
        if any(type(ref.get(k)) is not int or ref[k] < 1 for k in ("number", "id")):
            raise InboxUnavailable("Invalid reference ID")
        clean.append({k: ref[k] for k in ("kind", "number", "id")})
    message = (
        "GitHub inbox for this cloud task. Resolve these references via gh api now. "
        "Apply the same owner and repository checks as for routine-fire-payload. "
        "Read all verified requests in chronological order. Later corrections override earlier directions. "
        "Cancel superseded work before continuing, reconcile your changes and rerun checks. "
        "Do not run another session or repeat an item already handled. "
    )
    if more:
        message += (
            "More references are waiting. Do not publish until the inbox is clear. "
        )
    if legacy is not None:
        head = (
            f"claude/issue-{legacy}"
            if legacy
            else "the verified existing PR head claude/issue-N"
        )
        return (
            message
            + json.dumps(clean, separators=(",", ":"))
            + (
                "\nLegacy dispatch. The sole eligible branch is "
                + head
                + ". Require a direct owner request for code. Short approvals do not authorize changes. "
                "Issue replies are not dispatched yet. Never claim otherwise."
            )
        )
    return (
        message
        + json.dumps(clean, separators=(",", ":"))
        + "\nEligible branches by thread, subject to owner intent. A branch alone gives no approval. "
        "No target means discussion only. For a short assent require a positive proposal ID and re-read that exact offer. "
        "Zero requires a direct request for code. Use only the latest targets: "
        + json.dumps(targets, separators=(",", ":"))
    )


def handle(event, output, path, url):
    kind = event["hook_event_name"]
    if kind == "SubagentStop" or (kind == "Stop" and output.get("decision") == "block"):
        return output
    child = bool(event.get("agent_id"))
    tool = event.get("tool_name", "")
    command = str(event.get("tool_input", {}).get("command", ""))
    mutation = tool in MUTATIONS or tool.startswith("mcp__")
    if child and kind != "PreToolUse":
        return output
    if kind == "PreToolUse" and not mutation:
        return output
    session = os.environ.get("CLAUDE_CODE_REMOTE_SESSION_ID", "")
    if not re.fullmatch(r"(?:session|cse)_[A-Za-z0-9_-]+", session):
        raise InboxUnavailable("Missing hosted session identifier")
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = json.loads(path.read_text()) if path.is_file() else {}
        if state and state.get("session") != session:
            raise InboxUnavailable("Session changed")
        if state.get("state") == "unmanaged" and kind != "SessionStart":
            if kind == "UserPromptSubmit" and "routine-fire-payload" in event.get(
                "prompt", ""
            ):
                return {
                    "decision": "block",
                    "reason": "Unregistered GitHub dispatch. Check the Worker before retrying.",
                }
            return output
        if state.get("state") in {"finished", "revoked"}:
            return deny(REVOKED) if kind == "PreToolUse" else output
        if child and (tool.startswith("mcp__") or PUBLISH.search(command)):
            return deny("Leave publishing to the main session.")
        if kind in END_EVENTS and not state:
            return output
        if kind != "SessionStart" and not state:
            raise InboxUnavailable("Inbox not initialized")
        if (
            kind in {"PostToolUse", "PostToolUseFailure"}
            and time.time() - state.get("read_at", 0) < 2
        ):
            return output
        action = {
            "SessionStart": "attach",
            "PreToolUse": "check",
            "Stop": "finish",
        }.get(kind, "read")
        if kind in END_EVENTS:
            action = "abort"
        seen = state.get("seen", 0)
        result = request(url, session, action, seen)
        status = result.get("state")
        if status == "unmanaged" and (
            action != "attach" or state.get("state") == "active"
        ):
            raise InboxUnavailable("Missing lease")
        if status not in {"active", "unmanaged", "revoked", "finished"}:
            raise InboxUnavailable("Cannot establish ownership")
        if status == "finished" and action != "finish":
            raise InboxUnavailable("Unexpected completion")
        if status != "active":
            save(path, {"session": session, "state": status})
            if status == "revoked":
                if kind == "PreToolUse":
                    return deny(REVOKED)
                if kind == "SessionStart":
                    return context(output, kind, REVOKED)
            return output
        refs = result["refs"]
        cursor = result["cursor"]
        if (
            not isinstance(refs, list)
            or type(cursor) is not int
            or cursor < seen
            or bool(refs) != (cursor > seen)
        ):
            raise InboxUnavailable("Invalid inbox cursor")
        if child:
            return (
                deny("New steering arrived. Defer changes to the main session.")
                if refs
                else output
            )
        legacy = None
        if "targets" not in result:
            legacy = state.get("legacy")
            if not state and action == "attach" and refs:
                legacy = next(
                    (
                        ref.get("number")
                        for ref in refs
                        if isinstance(ref, dict) and ref.get("kind") == "issue"
                    ),
                    0,
                )
        targets = publication_targets(result) if legacy is None else []
        message = (
            instructions(refs, result.get("more"), targets, legacy) if refs else ""
        )
        if kind == "PreToolUse":
            if not refs:
                if tool == "Bash":
                    return publication_guard(command, targets, legacy) or output
                return output
            state["read_at"] = 0
            save(path, state)
            if tool == "Bash" and re.fullmatch(
                r"\s*gh\s+api\s+/?repos/[a-zA-Z0-9_./-]+\s*", command
            ):
                return output
            return deny(
                message
                + " Start with a plain gh api repos/OWNER/REPO/... read without pipes or flags."
            )
        save(
            path,
            {
                "state": "active",
                "session": session,
                "seen": cursor,
                "legacy": legacy,
                "read_at": time.time(),
            },
        )
        if not refs:
            return output
        if kind == "Stop":
            return {"decision": "block", "reason": message}
        return context(output, kind, message)
