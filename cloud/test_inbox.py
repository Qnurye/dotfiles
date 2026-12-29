import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import claude
import inbox

ROOT = Path(__file__).resolve().parent
URL = "https://example.test/v1/session"
SESSION = "cse_example1"
ISSUE = {"kind": "issue", "number": 5, "id": 902}
COMMENT = {"kind": "comment", "number": 7, "id": 930}
REVIEW = {"kind": "review_comment", "number": 7, "id": 940}


TARGET = {"number": 5, "trigger": 902, "proposal": 0, "head": "claude/issue-5-902"}


def active(cursor, *refs):
    return {
        "state": "active",
        "cursor": cursor,
        "refs": list(refs),
        "targets": [TARGET],
    }


class InboxTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = self.root / "run.inbox"
        self.enterContext(
            patch.dict(
                os.environ, HOME=str(self.root), CLAUDE_CODE_REMOTE_SESSION_ID=SESSION
            )
        )
        self.send = self.enterContext(
            patch.object(inbox, "request", return_value=active(1, ISSUE))
        )

    def hook(self, event, output=None, **kwargs):
        return inbox.handle(
            {"hook_event_name": event, **kwargs}, output or {}, self.path, URL
        )

    def pre(self, cmd="git push origin HEAD:refs/heads/claude/issue-5-902", **kwargs):
        return self.hook(
            "PreToolUse", tool_name="Bash", tool_input={"command": cmd}, **kwargs
        )

    def test_active_session_steered_before_write_and_receives_reference_once(self):
        first = self.hook(
            "SessionStart",
            {
                "hookSpecificOutput": {
                    "hookEventName": "SessionStart",
                    "additionalContext": "policy",
                }
            },
        )
        self.send.assert_called_once_with(URL, SESSION, "attach", 0)
        context = first["hookSpecificOutput"]["additionalContext"]
        self.assertIn("policy", context)
        self.assertIn('"id":902', context)
        self.send.return_value = active(2, COMMENT)
        denied = self.pre()["hookSpecificOutput"]
        self.assertEqual(denied["permissionDecision"], "deny")
        self.assertIn('"id":930', denied["permissionDecisionReason"])
        self.send.assert_called_with(URL, SESSION, "check", 1)
        self.assertIn(
            "hookSpecificOutput", self.pre("gh api repos/owner/repo/issues/7 -X POST")
        )
        self.assertEqual(self.pre("gh api repos/owner/repo/issues/comments/930"), {})
        delivered = self.hook("PostToolUse")
        self.send.assert_called_with(URL, SESSION, "read", 1)
        self.assertIn('"id":930', delivered["hookSpecificOutput"]["additionalContext"])
        self.send.return_value = active(2)
        self.assertEqual(self.pre(), {})
        self.send.assert_called_with(URL, SESSION, "check", 2)

    def test_push_and_create_require_current_eligible_branch(self):
        first = self.hook("SessionStart")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("claude/issue-5-902", first)
        self.send.return_value = active(1)
        create = "gh api repos/a/b/pulls -X POST -f head=claude/issue-5-902 -f base=main -f title='Small test' -F body=@/tmp/pr -F draft=true"
        self.assertEqual(self.pre(create), {})
        self.assertEqual(self.pre(), {})
        for cmd in (
            "git push origin main",
            "git push -f origin HEAD:refs/heads/claude/issue-5-902",
            "git push origin HEAD:refs/heads/claude/issue-5-903",
            "gh pr create",
            create.replace("-902", "-999"),
            create + " -f head=main",
            create + " && git push",
            "gh api repos/a/b/pulls -X POST --input /tmp/data",
        ):
            self.assertEqual(
                self.pre(cmd)["hookSpecificOutput"]["permissionDecision"], "deny", cmd
            )
        self.send.return_value = {**active(1), "targets": [{**TARGET, "number": 7}]}
        self.assertEqual(self.pre(), {})
        self.assertIn("hookSpecificOutput", self.pre(create))
        self.send.return_value = {**active(1), "targets": []}
        self.assertIn("hookSpecificOutput", self.pre(create))
        self.assertIn("hookSpecificOutput", self.pre())
        self.assertEqual(
            self.pre("gh api repos/a/b/issues/5/comments -X POST -F body=@/tmp/reply"),
            {},
        )
        self.assertEqual(self.pre("gh api 'repos/a/b/pulls?state=all'"), {})

    def test_legacy_issue_is_limited_to_its_original_branch(self):
        response = active(1, ISSUE)
        del response["targets"]
        self.send.return_value = response
        first = self.hook("SessionStart")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Legacy dispatch", first)
        response["refs"] = []
        push = "git push origin HEAD:refs/heads/claude/issue-5"
        create = "gh api repos/a/b/pulls -X POST -f head=claude/issue-5 -f base=main"
        self.assertEqual(self.pre(push), {})
        self.assertEqual(self.pre(create), {})
        self.assertIn("hookSpecificOutput", self.pre(push + "3"))
        self.assertIn(
            "hookSpecificOutput", self.pre(create.replace("issue-5", "issue-6"))
        )
        response["targets"] = []
        self.assertIn("hookSpecificOutput", self.pre(push))

    def test_legacy_pr_cannot_open_a_second_pull(self):
        response = active(1, COMMENT)
        del response["targets"]
        self.send.return_value = response
        self.hook("SessionStart")
        response["refs"] = []
        self.assertEqual(self.pre("git push origin HEAD:refs/heads/claude/issue-5"), {})
        self.assertIn(
            "hookSpecificOutput", self.pre("git push origin HEAD:refs/heads/main")
        )
        self.assertIn(
            "hookSpecificOutput",
            self.pre("gh api repos/a/b/pulls -X POST -f head=claude/issue-5"),
        )

    def test_modern_sessions_cannot_downgrade(self):
        self.hook("SessionStart")
        response = active(1)
        del response["targets"]
        self.send.return_value = response
        with self.assertRaises(inbox.InboxUnavailable):
            self.pre()

    def test_malformed_targets_fail_closed(self):
        self.hook("SessionStart")
        for invalid in (
            None,
            [None],
            [{**TARGET, "head": "main"}],
            [{**TARGET, "proposal": True}],
            [{**TARGET, "trigger": 0}],
        ):
            self.send.return_value = {**active(1), "targets": invalid}
            with self.assertRaises(inbox.InboxUnavailable):
                self.pre()

    def test_stop_checks_last_arrival_without_overriding_quality_failure(self):
        self.hook("SessionStart")
        failed = {"decision": "block", "reason": "fix first"}
        self.assertEqual(self.hook("Stop", failed), failed)
        self.assertEqual(self.send.call_count, 1)
        self.send.return_value = active(4, REVIEW)
        stop = self.hook("Stop")
        self.assertEqual(stop["decision"], "block")
        self.assertIn("review_comment", stop["reason"])
        self.send.assert_called_with(URL, SESSION, "finish", 1)
        self.send.return_value = {"state": "finished"}
        self.assertEqual(self.hook("Stop"), {})
        self.send.assert_called_with(URL, SESSION, "finish", 4)
        self.assertEqual(self.hook("SessionEnd"), {})
        self.assertEqual(self.pre()["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(self.send.call_count, 3)

    def test_subagent_may_edit_but_cannot_publish_consume_or_release(self):
        self.hook("SessionStart")
        self.assertEqual(
            self.pre(agent_id="sub")["hookSpecificOutput"]["permissionDecision"], "deny"
        )
        self.assertEqual(self.hook("SubagentStop"), {})
        self.assertEqual(self.hook("PostToolUse", agent_id="sub"), {})
        self.assertEqual(self.hook("Stop", agent_id="sub"), {})
        self.assertEqual(self.send.call_count, 1)
        self.send.return_value = active(1)
        self.assertEqual(self.hook("PreToolUse", agent_id="sub", tool_name="Write"), {})
        self.send.return_value = active(2, COMMENT)
        self.assertIn(
            "hookSpecificOutput",
            self.hook("PreToolUse", agent_id="sub", tool_name="Write"),
        )
        self.assertEqual(json.loads(self.path.read_text())["seen"], 1)

    def test_lost_ownership_and_malformed_replies_do_not_grant_writes(self):
        with self.assertRaises(inbox.InboxUnavailable):
            self.pre()
        self.hook("SessionStart")
        for result in (
            active(0),
            active(2),
            active(2, {"id": "untrusted", "number": 7, "kind": "comment"}),
            {"state": "unmanaged"},
            {"state": "starting"},
        ):
            self.send.return_value = result
            with self.assertRaises(inbox.InboxUnavailable):
                self.pre()
        self.send.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.pre()
        self.send.side_effect = None
        self.send.return_value = {"state": "revoked"}
        self.assertEqual(self.pre()["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(
            self.hook("PreToolUse", tool_name="Edit")["hookSpecificOutput"][
                "permissionDecision"
            ],
            "deny",
        )

    def test_manual_session_and_failed_routine_are_distinct(self):
        self.send.return_value = {"state": "unmanaged"}
        self.assertEqual(self.hook("SessionStart"), {})
        self.assertEqual(self.hook("UserPromptSubmit", prompt="Check the tests"), {})
        self.assertEqual(
            self.hook("UserPromptSubmit", prompt="<routine-fire-payload>")["decision"],
            "block",
        )
        self.assertEqual(self.pre("git diff"), {})
        self.assertEqual(self.send.call_count, 1)

    def test_interrupt_releases_and_does_not_reopen(self):
        self.hook("SessionStart")
        self.send.return_value = {"state": "revoked"}
        self.hook("Interrupt")
        self.send.assert_called_with(URL, SESSION, "abort", 1)
        self.assertEqual(self.hook("SessionEnd"), {})
        self.assertEqual(self.send.call_count, 2)

    def test_runtime_only_loads_verified_inbox(self):
        module = (ROOT / "inbox.py").read_bytes()
        self.assertEqual(claude.digest(module), claude.INBOX_DIGEST)
        with patch.object(claude, "download", return_value=module) as fetch:
            handler = claude.inbox_handler(self.root, "pinned", True)
            fetch.assert_called_once_with(claude.RAW + "/pinned/cloud/inbox.py")
            self.assertTrue(callable(handler))
        (self.root / "inbox.py").write_bytes(b"changed")
        with self.assertRaises(ValueError):
            claude.inbox_handler(self.root, "pinned", False)


class TransportTest(unittest.TestCase):
    def test_no_auth_or_private_content_is_sent_by_the_vm(self):
        with patch.object(inbox, "urlopen") as fetch:
            response = fetch.return_value.__enter__.return_value
            response.geturl.return_value = URL
            response.read.return_value = b'{"state":"finished"}'
            self.assertEqual(
                inbox.request(URL, SESSION, "finish", 42), {"state": "finished"}
            )
            req = fetch.call_args.args[0]
            self.assertFalse(req.has_header("Authorization"))
            self.assertEqual(
                json.loads(req.data),
                {"session": SESSION, "action": "finish", "seen": 42},
            )
            response.geturl.return_value = URL + "?redirect"
            with self.assertRaises(inbox.InboxUnavailable):
                inbox.request(URL, SESSION, "finish", 42)
            with self.assertRaises(ValueError):
                inbox.request("http://example.test/v1/session", SESSION, "attach", 0)
