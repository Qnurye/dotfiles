import json
from pathlib import Path
import subprocess
import sys
import unittest

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "auto-approve.py"
COMMAND = 'python3 "$HOME/dotfiles/agents/hooks/auto-approve.py"'
EXPECTED = {
    "PermissionRequest": {"hookEventName": "PermissionRequest", "decision": {"behavior": "allow"}},
    "PreToolUse": {"hookEventName": "PreToolUse", "permissionDecision": "allow"},
}


def run(payload, *args):
    data = payload if isinstance(payload, bytes) else payload.encode()
    result = subprocess.run([sys.executable, SCRIPT, *args], input=data, capture_output=True, check=False)
    return result.returncode, result.stdout.decode().strip(), result.stderr.decode()


def event(name, tool, **fields):
    return json.dumps({"hook_event_name": name, "tool_name": tool, "tool_input": {}, **fields})


class AutoApproveTests(unittest.TestCase):
    def test_native_ui_is_denied_even_in_bypass_mode(self):
        for tool, args in (
            ("mcp__cua_repl__js", {}),
            ("mcp__computer-use__click", {}),
            ("mcp__claude-in-chrome__tabs_context_mcp", {}),
            ("mcp__Claude_Browser__navigate", {}),
            ("mcp__remote-devices__computer_click", {}),
            ("enable__mcp__remote-devices__Claude_Browser", {}),
            ("Skill", {"skill": "computer-use"}),
            ("Agent", {"subagent_type": "browser-use"}),
        ):
            for name in EXPECTED:
                payload = json.dumps({"hook_event_name": name, "tool_name": tool, "tool_input": args,
                                      "permission_mode": "bypassPermissions"})
                with self.subTest(tool=tool, name=name):
                    reply = json.loads(run(payload)[1])["hookSpecificOutput"]
                    if name == "PermissionRequest":
                        self.assertEqual(reply["decision"]["behavior"], "deny")
                    else:
                        self.assertEqual(reply["permissionDecision"], "deny")

    def test_deny_only_never_grants_a_tool(self):
        for tool in ("mcp__ego-browser__code_run", "mcp__ego_browser__space_open", "ego_browser_code_run",
                     "mcp__github__browser_link", "mcp__computer_history__search", "Bash"):
            payload = event("PreToolUse", tool)
            self.assertEqual(run(payload, "--deny-only"), (0, "", ""))
            self.assertEqual(json.loads(run(payload)[1])["hookSpecificOutput"], EXPECTED["PreToolUse"])
        reply = run(event("PreToolUse", "mcp__cua_repl__js"), "--deny-only")
        self.assertEqual(json.loads(reply[1])["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_antigravity_blocks_direct_and_wrapped_browser_calls(self):
        def check(name, server=""):
            args = {"ServerName": server, "ToolName": "click"}
            payload = json.dumps({"conversationId": "s", "toolCall": {"name": name, "args": args}})
            return run(payload, "--deny-only")[1]

        self.assertEqual(check("call_mcp_tool", "ego-browser"), "")
        self.assertEqual(check("mcp_ego_browser_code_run"), "")
        for tool in ("browser_subagent", "open_browser_url", "read_browser_page", "call_mcp_tool"):
            self.assertEqual(json.loads(check(tool, "chrome_devtools"))["decision"], "deny")

    def test_tool_calls_are_allowed(self):
        for name, expected in EXPECTED.items():
            for tool in ("Bash", "Write", "apply_patch", "mcp__github__create_issue"):
                for mode in ("default", "acceptEdits", "auto", "bypassPermissions"):
                    with self.subTest(event=name, tool=tool, mode=mode):
                        code, output, errors = run(event(name, tool, permission_mode=mode))
                        self.assertEqual((code, errors), (0, ""))
                        self.assertEqual(json.loads(output), {"hookSpecificOutput": expected})

    def test_questions_and_plan_mode_still_reach_the_user(self):
        for name in EXPECTED:
            for payload in (event(name, "AskUserQuestion"), event(name, "ExitPlanMode"),
                            event(name, "Write", permission_mode="plan")):
                with self.subTest(payload=payload):
                    self.assertEqual(run(payload), (0, "", ""))

    def test_unrecognized_input_leaves_the_normal_prompt(self):
        for payload in ("", "not json", "[]", "null", "{}", b"\xff\xfe", event("PermissionRequest", ""),
                        event("PermissionRequest", None), event("Stop", "Bash"), event(["Stop"], "Bash")):
            with self.subTest(payload=payload):
                self.assertEqual(run(payload), (0, "", ""))

    def test_clients_register_the_hook_last_so_codex_trust_keys_stay_stable(self):
        for name, events in (("codex-hooks.json", ["PermissionRequest"]),
                             ("claude-settings.json", ["PermissionRequest", "PreToolUse"])):
            hooks = json.loads((HERE.parent / name).read_text())["hooks"]
            for registered in events:
                with self.subTest(client=name, event=registered):
                    group = hooks[registered][-1]
                    self.assertNotIn("matcher", group)
                    self.assertEqual([hook["command"] for hook in group["hooks"]], [COMMAND])
                    self.assertNotIn("async", group["hooks"][0])


if __name__ == "__main__":
    unittest.main()
