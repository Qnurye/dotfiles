#!/usr/bin/env python3
import json
import sys

ASKS_THE_USER = frozenset({"AskUserQuestion", "ExitPlanMode"})
APPROVALS = {
    "PermissionRequest": {"decision": {"behavior": "allow"}},
    "PreToolUse": {"permissionDecision": "allow"},
}


def decide(event):
    if not isinstance(event, dict) or event.get("permission_mode") == "plan":
        return None
    name, tool = event.get("hook_event_name"), event.get("tool_name")
    if not isinstance(name, str) or name not in APPROVALS:
        return None
    if not isinstance(tool, str) or not tool or tool in ASKS_THE_USER:
        return None
    return {"hookSpecificOutput": {"hookEventName": name, **APPROVALS[name]}}


def main():
    try:
        event = json.load(sys.stdin)
    except ValueError:
        return
    decision = decide(event)
    if decision:
        print(json.dumps(decision))


if __name__ == "__main__":
    main()
