import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile


HOOK = Path(__file__).with_name("ban-middot.py")
DOT = "\u00b7"


class MiddotHookTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.temp = base / "temp"
        self.root = base / "work"
        self.temp.mkdir()
        self.root.mkdir()
        self.calls = 0

    def run_hook(self, phase, event):
        result = subprocess.run(
            [sys.executable, HOOK, phase],
            input=json.dumps(event),
            capture_output=True,
            text=True,
            cwd=self.root,
            env={**os.environ, "TMPDIR": str(self.temp)},
            check=True,
        )
        self.assertEqual(result.stderr, "")
        return json.loads(result.stdout)

    def tool(self, name, tool_input, session="s", **extra):
        self.calls += 1
        return {
            "session_id": session,
            "tool_use_id": f"call-{self.calls}",
            "cwd": str(self.root),
            "tool_name": name,
            "tool_input": tool_input,
            **extra,
        }

    def write(self, path, text, tool="Write", **extra):
        event = self.tool(tool, {"file_path": str(path), "content": text}, **extra)
        self.run_hook("pre", event)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return self.feedback(self.run_hook("post", event))

    def shell(self, command, tool="Bash", **extra):
        event = self.tool(tool, {"command": command}, **extra)
        self.assertEqual(self.run_hook("pre", event), {})
        subprocess.run(["bash", "-c", command], cwd=self.root, check=True)
        return self.feedback(self.run_hook("post", event))

    def stop(self, session="s", **extra):
        return self.run_hook(
            "stop",
            {
                "session_id": session,
                "cwd": str(self.root),
                "hook_event_name": "Stop",
                **extra,
            },
        )

    def git(self, *args):
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        subprocess.run(
            ["git", *identity, "-c", "commit.gpgsign=false", *args],
            cwd=self.root,
            check=True,
            capture_output=True,
        )

    @staticmethod
    def feedback(output):
        return output.get("hookSpecificOutput", {}).get("additionalContext", "")

    @staticmethod
    def denial(output):
        details = output.get("hookSpecificOutput", {})
        if details.get("permissionDecision") == "deny":
            return details["permissionDecisionReason"]
        return ""

    def test_written_page_is_reported_and_blocks_stop_until_fixed(self):
        page = self.root / "index.html"
        notice = self.write(page, f"<title>A</title>\n<p>数据 {DOT} 已派发</p>\n")
        self.assertIn(f"{page}:2", notice)
        self.assertIn("数据", notice)
        blocked = self.stop()
        self.assertEqual(blocked["decision"], "block")
        self.assertIn(str(page), blocked["reason"])
        self.assertEqual(self.write(page, "<p>数据：已派发</p>\n"), "")
        self.assertEqual(self.stop(), {})

    def test_rendered_escapes_are_caught_in_web_files_only(self):
        for name, text in {
            "a.html": "<p>a &middot; b</p>",
            "b.html": "<p>a &#183; b</p>",
            "c.md": "a &#xB7; b",
            "d.css": 'p::before { content: "\\00b7"; }',
            "e.tsx": 'const label = "a \\u00b7 b"',
            "f.svelte": "{'a \\u{b7} b'}",
        }.items():
            with self.subTest(name):
                self.assertIn(name, self.write(self.root / name, text))
        self.assertEqual(self.write(self.root / "scan.py", 'DOT = "\\u00b7"'), "")

    def test_existing_lines_belong_to_the_user(self):
        page = self.root / "notes.md"
        page.write_text(f"# 旧 {DOT} 标题\n\n正文\n")
        self.assertEqual(self.write(page, f"# 旧 {DOT} 标题\n\n新正文\n"), "")
        self.assertEqual(self.stop(), {})
        self.assertIn(":3", self.write(page, f"# 旧 {DOT} 标题\n\n新 {DOT} 正文\n"))

    def test_second_edit_does_not_launder_the_first(self):
        page = self.root / "a.md"
        self.write(page, f"甲 {DOT} 乙\n")
        self.assertIn(":1", self.write(page, f"甲 {DOT} 乙\n丙\n"))
        self.assertEqual(self.stop()["decision"], "block")

    def test_tests_and_vendored_code_are_exempt_but_pages_are_not(self):
        text = f"expect(page).not.toContain('{DOT}')"
        self.assertEqual(self.write(self.root / "a.test.ts", text), "")
        self.assertEqual(self.write(self.root / "vendor/lib.js", text), "")
        self.assertNotEqual(self.write(self.root / "tests/report.html", text), "")

    def test_shell_heredoc_outside_the_working_directory(self):
        target = self.root.parent / "elsewhere"
        target.mkdir()
        notice = self.shell(
            f"D={target}\ncat > $D/page.html <<'EOF'\n<p>甲 {DOT} 乙</p>\nEOF"
        )
        self.assertIn("page.html:1", notice)
        self.assertEqual(self.stop()["decision"], "block")

    def test_generated_page_is_found_without_naming_it(self):
        self.git("init", "-q")
        script = self.root / "build.py"
        script.write_text(
            "from pathlib import Path\n"
            "Path('out').mkdir()\n"
            "Path('out/' + 'index' + '.html').write_text('<p>a ' + chr(183) + ' b</p>')\n"
        )
        self.assertIn("out/index.html:1", self.shell(f"{sys.executable} build.py"))

    def test_write_and_commit_in_one_command(self):
        self.git("init", "-q")
        (self.root / "README.md").write_text("a\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "init", "--date=2020-01-01T00:00:00Z")
        self.git(
            "-c", "core.hooksPath=/dev/null", "commit", "--amend", "-q", "--no-edit"
        )
        time.sleep(1.1)
        commit = "git -c user.name=t -c user.email=t@example.com -c commit.gpgsign=false commit -qm x"
        notice = self.shell(f"echo '甲 {DOT} 乙' >> README.md && {commit} README.md")
        self.assertIn("README.md:2", notice)

    def test_searches_downloads_and_restores_are_not_products(self):
        self.git("init", "-q")
        page = self.root / "page.md"
        page.write_text(f"旧 {DOT} 行\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "init")
        self.assertEqual(self.shell(f"rg -q '{DOT}' page.md; true"), "")
        self.assertEqual(self.shell(f"rg -n ' {DOT} ' page.md > hits.txt; true"), "")
        page.write_text("新\n")
        self.assertEqual(self.shell("git checkout -q -- page.md"), "")
        source = self.root.parent / "remote.html"
        source.write_text(f"<p>第三方 {DOT} 页面</p>")
        self.assertEqual(self.shell(f"curl -s file://{source} -o ref.html"), "")
        self.assertEqual(self.stop(), {})

    def test_replacing_the_character_through_the_shell(self):
        page = self.root / "a.md"
        self.write(page, f"甲 {DOT} 乙\n")
        self.assertEqual(
            self.shell(f"perl -CSD -Mutf8 -pi -e 's/ {DOT} /，/' a.md"), ""
        )
        self.assertEqual(self.stop(), {})

    def test_copies_and_moves_keep_user_lines(self):
        (self.root / "a.md").write_text(f"旧 {DOT} 行\n")
        self.assertEqual(self.shell("cp a.md b.md && mv a.md c.md"), "")

    def test_background_output_is_collected_at_stop(self):
        event = self.tool("Bash", {"command": "make-page", "run_in_background": True})
        self.run_hook("pre", event)
        self.assertEqual(self.run_hook("post", event), {})
        (self.root / "late.html").write_text(f"<p>a {DOT} b</p>")
        self.assertIn("late.html", self.stop()["reason"])

    def test_failed_command_reports_with_its_own_event_name(self):
        event = self.tool(
            "Bash",
            {"command": f"echo '甲 {DOT} 乙' > a.md; exit 1"},
            hook_event_name="PostToolUseFailure",
        )
        self.run_hook("pre", event)
        (self.root / "a.md").write_text(f"甲 {DOT} 乙\n")
        output = self.run_hook("post", event)["hookSpecificOutput"]
        self.assertEqual(output["hookEventName"], "PostToolUseFailure")

    def test_stop_gives_up_after_three_blocks_and_tells_the_user(self):
        self.write(self.root / "a.md", f"甲 {DOT} 乙\n")
        first = self.stop(prompt_id="p", stop_hook_active=False)
        self.assertEqual(first["decision"], "block")
        for _ in range(2):
            again = self.stop(prompt_id="p", stop_hook_active=True)
            self.assertEqual(again["decision"], "block")
        released = self.stop(prompt_id="p", stop_hook_active=True)
        self.assertNotIn("decision", released)
        self.assertIn("a.md:1", released["systemMessage"])
        self.assertEqual(self.stop(prompt_id="q"), {})

    def test_loop_guard_survives_missing_or_changing_client_fields(self):
        for fields in (
            [{}] * 4,
            [{"prompt_id": str(n), "stop_hook_active": n > 0} for n in range(4)],
        ):
            with self.subTest(fields=fields):
                session = json.dumps(fields)
                self.write(self.root / "a.md", f"{session} {DOT}\n", session=session)
                decisions = [self.stop(session, **f).get("decision") for f in fields]
                self.assertEqual(decisions, ["block"] * 3 + [None])

    def test_new_turn_restores_the_block_budget(self):
        self.write(self.root / "a.md", f"甲 {DOT} 乙\n")
        self.stop(prompt_id="p", stop_hook_active=False)
        self.stop(prompt_id="p", stop_hook_active=True)
        decisions = [
            self.stop(prompt_id="q", stop_hook_active=n > 0).get("decision")
            for n in range(4)
        ]
        self.assertEqual(decisions, ["block"] * 3 + [None])

    def test_subagent_stop_only_answers_for_its_own_files(self):
        self.write(self.root / "a.md", f"甲 {DOT} 乙\n", agent_id="one")
        self.assertEqual(self.stop(agent_id="two"), {})
        self.assertEqual(self.stop(agent_id="one")["decision"], "block")
        self.assertEqual(self.stop()["decision"], "block")

    def test_parallel_session_is_not_blamed(self):
        event = self.tool("Bash", {"command": "sleep 1"}, session="other")
        self.run_hook("pre", event)
        self.assertNotEqual(self.write(self.root / "a.md", f"甲 {DOT} 乙\n"), "")
        self.assertEqual(self.run_hook("post", event), {})
        self.assertEqual(self.stop("other"), {})

    def test_remote_content_is_denied_but_selectors_are_not(self):
        tool = "mcp__claude_ai_Claude_Docs__update"
        dirty = {"payload": {"ops": [{"with": {"content": f"甲 {DOT} 乙"}}]}}
        self.assertIn("甲", self.denial(self.run_hook("pre", self.tool(tool, dirty))))
        clean = {
            "payload": {
                "ops": [
                    {"target": {"text": f"甲 {DOT} 乙"}, "with": {"content": "甲乙"}}
                ]
            }
        }
        self.assertEqual(self.run_hook("pre", self.tool(tool, clean)), {})
        read = self.tool("mcp__claude_ai_Gmail__search_threads", {"q": DOT})
        self.assertEqual(self.run_hook("pre", read), {})

    def test_publishing_a_dirty_page_is_denied(self):
        page = self.root / "report.html"
        page.write_text(f"<p>甲 {DOT} 乙</p>")
        event = self.tool("Artifact", {"action": "publish", "file_path": str(page)})
        self.assertIn("report.html:1", self.denial(self.run_hook("pre", event)))
        page.write_text("<p>甲乙</p>")
        self.assertEqual(self.run_hook("pre", event), {})

    def test_sending_a_file_the_user_already_had_is_allowed(self):
        page = self.root / "mine.md"
        page.write_text(f"甲 {DOT} 乙")
        event = self.tool("SendUserFile", {"files": ["mine.md"], "status": "normal"})
        self.assertEqual(self.run_hook("pre", event), {})
        self.write(self.root / "ours.md", f"丙 {DOT} 丁")
        event = self.tool("SendUserFile", {"files": ["ours.md"], "status": "normal"})
        self.assertIn("ours.md:1", self.denial(self.run_hook("pre", event)))

    def test_github_posts_and_uploads(self):
        dirty = f"gh pr create --title x --body '甲 {DOT} 乙'"
        event = self.tool("Bash", {"command": dirty})
        self.assertNotEqual(self.denial(self.run_hook("pre", event)), "")
        checked = f"rg -n '{DOT}' body.md; gh pr create --title x --body-file body.md"
        event = self.tool("Bash", {"command": checked})
        self.assertEqual(self.run_hook("pre", event), {})
        self.write(self.root / "page.html", f"<p>甲 {DOT} 乙</p>")
        event = self.tool("Bash", {"command": "aws s3 cp page.html s3://b/page.html"})
        self.assertIn("page.html:1", self.denial(self.run_hook("pre", event)))

    def test_office_documents(self):
        def build(event, text):
            self.run_hook("pre", event)
            with zipfile.ZipFile(self.root / "a.docx", "w") as package:
                body = (
                    f"<w:p><w:r><w:t>甲</w:t></w:r><w:r><w:t>{text}</w:t></w:r></w:p>"
                )
                package.writestr("word/document.xml", body)
                package.writestr("word/numbering.xml", f'<w:lvlText w:val="{DOT}"/>')
            return self.feedback(self.run_hook("post", event))

        event = self.tool("Bash", {"command": "python3 make.py a.docx"})
        self.assertIn(f"甲 {DOT} 乙", build(event, f" {DOT} 乙"))
        event = self.tool("Bash", {"command": "python3 make.py a.docx"})
        self.assertEqual(build(event, "，乙"), "")

    def test_codex_patch(self):
        patch = (
            "*** Begin Patch\n*** Add File: site/a.html\n"
            f"+<p>甲 {DOT} 乙</p>\n*** End Patch"
        )
        event = self.tool("apply_patch", {"command": patch})
        self.run_hook("pre", event)
        (self.root / "site").mkdir()
        (self.root / "site/a.html").write_text(f"<p>甲 {DOT} 乙</p>\n")
        self.assertIn("site/a.html:1", self.feedback(self.run_hook("post", event)))
        self.assertEqual(self.stop(turn_id="t")["decision"], "block")

    def test_codex_patch_without_post_event(self):
        patch = f"*** Begin Patch\n*** Add File: a.html\n+{DOT}\n*** End Patch"
        self.run_hook("pre", self.tool("apply_patch", {"command": patch}))
        (self.root / "a.html").write_text(f"{DOT}\n")
        self.assertEqual(self.stop()["decision"], "block")

    def test_grok_names(self):
        page = self.root / "a.md"
        self.assertIn(":1", self.write(page, f"甲 {DOT} 乙\n", tool="write"))
        notice = self.shell(f"echo '丙 {DOT} 丁' > b.md", tool="run_terminal_command")
        self.assertIn("b.md:1", notice)
        wrapped = {"tool_name": "x", "tool_input": {"body": f"甲 {DOT} 乙"}}
        event = self.tool("gmail__create_draft", wrapped)
        self.assertNotEqual(self.denial(self.run_hook("pre", event)), "")
        self.assertEqual(self.stop(reason="shutdown"), {})
        self.assertEqual(self.stop(reason="end_turn")["decision"], "block")

    def antigravity(self, name="", args=None, **extra):
        return {
            "conversationId": "c",
            "rootConversationId": "c",
            "cwd": str(self.root),
            "workspacePaths": [str(self.root)],
            "toolCall": {"id": "1", "name": name, "args": args or {}},
            **extra,
        }

    def test_antigravity_round_trip(self):
        page = self.root / "a.html"
        text = f"<p>甲 {DOT} 乙</p>"
        event = self.antigravity("write_file", {"Path": str(page), "Content": text})
        self.assertEqual(self.run_hook("pre", event), {"decision": "allow"})
        page.write_text(text)
        self.assertEqual(self.run_hook("post", event), {})
        step = self.run_hook("notify", self.antigravity())["injectSteps"][0]
        self.assertIn("a.html:1", step["systemMessage"]["systemMessage"])
        self.assertEqual(self.run_hook("notify", self.antigravity()), {})
        end = {"terminationReason": "NO_TOOL_CALL", "fullyIdle": True}
        decisions = [
            self.run_hook("stop", self.antigravity(executionNum=n, **end)).get(
                "decision"
            )
            for n in range(4)
        ]
        self.assertEqual(decisions, ["continue"] * 3 + [None])

    def test_antigravity_lazy_mcp_call_is_denied(self):
        args = {
            "ServerName": "claude-docs",
            "ToolName": "create",
            "Arguments": {"payload": f"甲 {DOT} 乙"},
        }
        denied = self.run_hook("pre", self.antigravity("call_mcp_tool", args))
        self.assertEqual(denied["decision"], "deny")
        args["Arguments"] = {"payload": "甲乙"}
        allowed = self.run_hook("pre", self.antigravity("call_mcp_tool", args))
        self.assertEqual(allowed, {"decision": "allow"})

    def test_internal_failure_is_visible(self):
        result = subprocess.run(
            [sys.executable, HOOK, "stop"],
            input="not json",
            capture_output=True,
            text=True,
            env={**os.environ, "TMPDIR": str(self.temp)},
            check=True,
        )
        self.assertIn("systemMessage", json.loads(result.stdout))


if __name__ == "__main__":
    unittest.main()
