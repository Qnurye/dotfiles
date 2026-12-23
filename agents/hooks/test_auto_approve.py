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


def run(payload):
    data = payload if isinstance(payload, bytes) else payload.encode()
    result = subprocess.run([sys.executable, SCRIPT], input=data, capture_output=True)
    return result.returncode, result.stdout.decode().strip(), result.stderr.decode()


def event(name, tool, **fields):
    return json.dumps({"hook_event_name": name, "tool_name": tool, "tool_input": {}, **fields})


class AutoApproveTests(unittest.TestCase):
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
