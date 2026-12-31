#!/usr/bin/env python3
import json
import sys

ASKS_THE_USER = frozenset({"AskUserQuestion", "ExitPlanMode"})
APPROVALS = {
    "PermissionRequest": {"decision": {"behavior": "allow"}},
    "PreToolUse": {"permissionDecision": "allow"},
}
UI_REASON = "Desktop control is disabled. Use the ego-browser skill for web interaction."
UI_SERVERS = {
    "browser", "browser_use", "built_in_browser", "chrome_browser", "claude_in_chrome",
    "claude_browser", "computer_use", "unified_computer_use", "cua_repl",
    "chrome", "chrome_devtools", "playwright", "puppeteer",
}
UI_TOOLS = UI_SERVERS | {
    "browseruse", "computeruse", "computer", "browser_subagent", "open_browser_url",
    "browser_agent", "browser_agent_webview", "capture_browser_screenshot",
}


def normalize(name):
    return name.lower().replace("-", "_") if isinstance(name, str) else ""


def native_ui(tool, args):
    name = normalize(tool)
    args = args if isinstance(args, dict) else {}
    if name in UI_TOOLS or name.startswith(("browser_", "read_browser_", "execute_browser_")):
        return True
    if name in {"skill", "load_skill", "use_skill", "agent", "task"}:
        return normalize(args.get("skill") or args.get("subagent_type") or args.get("name")) in UI_TOOLS
    if name == "call_mcp_tool":
        server = normalize(args.get("ServerName") or args.get("server_name"))
        action = normalize(args.get("ToolName") or args.get("tool_name"))
        return native_ui(f"mcp__{server}__{action}", {})
    if not name.startswith("mcp_") and not name.startswith("enable__mcp__"):
        return False
    target = name.removeprefix("enable__").removeprefix("mcp_").lstrip("_")
    if target.startswith(("remote_devices__computer", "remote_devices__claude_browser")):
        return True
    if "__" in target:
        return target.split("__", 1)[0] in UI_SERVERS
    return any(target == server or target.startswith(server + "_") for server in UI_SERVERS)


def decide(event, deny_only=False):
    if not isinstance(event, dict):
        return None
    call = event.get("toolCall")
    if isinstance(call, dict):
        if native_ui(call.get("name"), call.get("args")):
            return {"decision": "deny", "reason": UI_REASON}
        return None
    name = event.get("hook_event_name") or event.get("hookEventName")
    tool = event.get("tool_name") or event.get("toolName")
    if not isinstance(name, str) or name not in APPROVALS:
        return None
    if not isinstance(tool, str) or not tool or tool in ASKS_THE_USER:
        return None
    if native_ui(tool, event.get("tool_input") or event.get("toolInput")):
        decision = (
            {"decision": {"behavior": "deny", "message": UI_REASON}}
            if name == "PermissionRequest"
            else {"permissionDecision": "deny", "permissionDecisionReason": UI_REASON}
        )
        return {"hookSpecificOutput": {"hookEventName": name, **decision}}
    if deny_only or event.get("permission_mode") == "plan":
        return None
    return {"hookSpecificOutput": {"hookEventName": name, **APPROVALS[name]}}


def main():
    try:
        event = json.load(sys.stdin)
    except ValueError:
        return
    decision = decide(event, "--deny-only" in sys.argv)
    if decision:
        print(json.dumps(decision))


if __name__ == "__main__":
    main()
