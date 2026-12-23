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
        self.home = base / "home"
        self.home.mkdir()
        self.calls = 0

    def run_hook(self, phase, event, hook=HOOK):
        result = subprocess.run(
            [sys.executable, hook, phase],
            input=json.dumps(event),
            capture_output=True,
            text=True,
            cwd=self.root,
            env=self.environment(),
            check=True,
            timeout=20,
        )
        self.assertEqual(result.stderr, "")
        return json.loads(result.stdout)

    def hook_with(self, setting, replacement):
        source = HOOK.read_text()
        self.assertIn(f"\n{setting}\n", source)
        changed = self.home / "changed-hook.py"
        changed.write_text(source.replace(f"\n{setting}\n", f"\n{replacement}\n"))
        return changed

    def environment(self):
        return {**os.environ, "TMPDIR": str(self.temp), "HOME": str(self.home)}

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
        subprocess.run(
            ["bash", "-c", command], cwd=self.root, env=self.environment(), check=True
        )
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
        step = self.run_hook("notify", self.antigravity())["injectSteps"][0]
        self.assertIn("告诉用户", step["systemMessage"]["systemMessage"])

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

    def background(self, command, task, **extra):
        event = self.tool(
            "Bash", {"command": command, "run_in_background": True}, **extra
        )
        self.run_hook("pre", event)
        event["tool_response"] = {"backgroundTaskId": task}
        self.run_hook("post", event)

    def test_editing_around_a_user_dot_keeps_it_the_users(self):
        page = self.root / "a.html"
        page.write_text(f"<p>甲 {DOT} 乙</p>\n<b>A</b> {DOT} <i>B</i>\n")
        kept = f"<p class='x'>甲 {DOT} 乙</p>\n<b>A</b> {DOT} <i>B</i>\n"
        self.assertEqual(self.write(page, kept), "")
        added = f"{kept}<b>C</b> {DOT} <i>D</i>\n"
        self.assertIn(":3", self.write(page, added))

    def test_repeating_a_user_separator_counts_as_new(self):
        page = self.root / "a.svelte"
        separator = f"<span>{DOT}</span>\n"
        page.write_text(separator)
        self.assertEqual(self.write(page, separator + "<p>x</p>\n"), "")
        self.assertIn(":2", self.write(page, separator * 2))

    def test_long_single_line_pages(self):
        rows = "".join(f"<li>第 {n} 项 {DOT} 就绪</li>" for n in range(400))
        self.assertIn("a.html:1", self.write(self.root / "a.html", f"<ul>{rows}</ul>"))
        bundle = "x=1;" * 2000 + f'e={{middot:"{DOT}"}};'
        page = f"<script>{bundle}</script>"
        self.assertEqual(self.write(self.root / "b.html", page), "")

    def test_shell_spellings_that_never_show_the_rendered_text(self):
        (self.root / "App.svelte").write_text("<p>{a} | {b}</p>\n")
        for name, command in {
            "App.svelte": f"perl -CSD -Mutf8 -pi -e 's/\\|/{DOT}/' App.svelte",
            "Card.svelte": "python3 -c \"open('Card.svelte','w').write('<p>a \\u00b7 b</p>')\"",
            "label.ts": f"python3 -c \"open('label.ts','w').write('{DOT}'.join(['a','b']))\"",
            "data.json": f"python3 -c \"import json;json.dump(['甲{DOT}乙'],open('data.json','w'))\"",
        }.items():
            with self.subTest(name):
                self.assertIn(name, self.shell(command))

    def test_shell_paths_built_from_variables_and_directories(self):
        (self.home / "Desktop").mkdir()
        (self.root / "report").mkdir()
        page = f"echo '<p>甲 {DOT} 乙</p>' >"
        for name, command in {
            "Desktop/a.html": f"{page} $HOME/Desktop/a.html",
            "Desktop/b.html": f'O="$HOME/Desktop"; {page} "${{O}}/b.html"',
            "temp/c.html": f"{page} ${{TMPDIR:-/tmp}}/c.html",
            "d.html": f'T=$(mktemp -d "$TMPDIR/tmp.XXXX"); {page} "$T/d.html"',
            "e f.html": f"{page} e\\ f.html",
            "report/deep/g.html": f"cd report && mkdir deep && cd deep && {page} g.html",
        }.items():
            with self.subTest(name):
                self.assertIn(name, self.shell(command))

    def test_large_commands_stay_fast(self):
        for filler in ("a" * 300_000, " " * 100_000, "\n" * 50_000, "a.b/c* " * 30_000):
            with self.subTest(filler[:7]):
                command = f"cat > big.html <<'EOF'\n{filler}\n甲 {DOT} 乙\nEOF"
                event = self.tool("Bash", {"command": command})
                self.run_hook("pre", event)
                (self.root / "big.html").write_text(f"{filler}\n甲 {DOT} 乙\n")
                self.assertIn("big.html", self.feedback(self.run_hook("post", event)))
                self.stop()
                (self.root / "big.html").unlink()

    def test_agent_transcripts_are_not_products(self):
        project = self.home / ".claude/projects/p"
        (project / "memory").mkdir(parents=True)
        transcript = project / "a.jsonl"
        transcript.write_text(f'{{"text": "旧 {DOT} 话"}}\n')
        command = (
            f"rg '旧 {DOT} 话' ~/.claude/projects/*/*.jsonl; cd ~/.claude/projects/p"
            f' && echo \'{{"text": "甲 {DOT} 乙"}}\' >> a.jsonl'
        )
        self.assertEqual(self.shell(command), "")
        self.assertEqual(self.stop(), {})
        note = f"echo '甲 {DOT} 乙' > ~/.claude/projects/p/memory/note.md"
        self.assertIn("note.md", self.shell(note))

    def test_slow_reading_does_not_hold_up_parallel_calls(self):
        reader = self.home / "pdftotext"
        reader.write_text('#!/bin/sh\ntouch "$HOME/reading"\nsleep 3\n')
        reader.chmod(0o755)
        (self.root / "a.pdf").write_bytes(b"%PDF")
        path = f"{self.home}{os.pathsep}{os.environ['PATH']}"
        slow = subprocess.Popen(
            [sys.executable, HOOK, "pre"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            env={**self.environment(), "PATH": path},
        )
        event = self.tool("Bash", {"command": "open a.pdf"})
        slow.stdin.write(json.dumps(event))
        slow.stdin.close()
        while not (self.home / "reading").exists():
            time.sleep(0.02)
        self.assertEqual(self.shell("echo hi > b.txt"), "")
        self.assertIsNone(slow.poll())
        self.assertEqual(json.loads(slow.stdout.read()), {})
        slow.stdout.close()
        slow.wait()

    def test_files_beyond_the_time_limit_are_disclosed(self):
        hurried = self.hook_with("READ_SECONDS = 5", "READ_SECONDS = 0")
        page = self.root / "old.html"
        page.write_text(f"<p>用户 {DOT} 原文</p>\n")

        event = self.tool("Bash", {"command": "python3 fix.py old.html"})
        self.assertEqual(self.run_hook("pre", event, hurried), {})
        page.write_text(f"<h1>新</h1>\n<p>用户 {DOT} 原文</p>\n")
        output = self.run_hook("post", event)
        self.assertEqual(self.feedback(output), "")
        self.assertIn(str(page), output["systemMessage"])

        command = f"echo '<p>甲 {DOT} 乙</p>' >> old.html"
        event = self.tool("Bash", {"command": command})
        self.run_hook("pre", event, hurried)
        page.write_text(page.read_text() + f"<p>甲 {DOT} 乙</p>\n")
        self.assertIn("old.html:3", self.feedback(self.run_hook("post", event)))

        output = self.run_hook(
            "stop", {"session_id": "s", "cwd": str(self.root)}, hurried
        )
        self.assertNotIn("decision", output)
        self.assertIn(str(page), output["systemMessage"])
        self.assertEqual(self.stop()["decision"], "block")

    def test_incomplete_globs_do_not_blame_the_user(self):
        for directory in range(40):
            (self.root / f"d{directory}/s").mkdir(parents=True)
        pages = [self.root / f"d{n}/s/p.html" for n in range(40)]
        limits = {
            "GLOB_LIMIT = 500": "GLOB_LIMIT = 1",
            "GLOB_SECONDS = 1": "GLOB_SECONDS = 0.000001",
        }
        for setting, replacement in limits.items():
            with self.subTest(setting):
                for number, page in enumerate(pages):
                    page.write_text(f"<p>用户{number} {DOT} 原文</p>\n")
                hook = self.hook_with(setting, replacement)
                command = f"python3 fix.py */*/*.html && echo '甲 {DOT} 乙'"
                event = self.tool("Bash", {"command": command}, session=setting)
                self.assertEqual(self.run_hook("pre", event, hook), {})
                for page in pages[:3]:
                    page.write_text(page.read_text() + f"<p>甲 {DOT} 乙</p>\n")
                output = self.run_hook("post", event)
                self.assertEqual(self.feedback(output).count("p.html:2"), 3)
                self.assertNotIn("p.html:1", self.feedback(output))
                self.assertGreaterEqual(output["systemMessage"].count("p.html"), 2)

    def test_unreadable_directories_do_not_stop_the_check(self):
        locked = self.root / "data/locked"
        locked.mkdir(parents=True)
        self.addCleanup(locked.chmod, 0o755)
        locked.chmod(0)
        event = self.tool("Bash", {"command": "python3 make.py data"})
        self.run_hook("pre", event)
        (self.root / "data/a.html").write_text(f"<p>甲 {DOT} 乙</p>\n")
        output = self.run_hook("post", event)
        self.assertIn("a.html:1", self.feedback(output))
        self.assertNotIn("systemMessage", output)

    def test_automounted_paths_are_not_probed(self):
        hosts = " ".join(f"/home/user{n}/a.html /net/h{n}/b" for n in range(300))
        event = self.tool("Bash", {"command": f"ssh box 'cd /home/user && ls {hosts}'"})
        started = time.monotonic()
        self.assertEqual(self.run_hook("pre", event), {})
        self.assertLess(time.monotonic() - started, 1.5)

    def test_relocated_user_pages_stay_the_users(self):
        self.git("init", "-q")
        (self.root / "docs").mkdir()
        (self.root / "guide").mkdir()
        (self.root / "docs/a.md").write_text(f"旧 {DOT} 行\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "init")
        self.assertEqual(self.shell("cp -r docs docs2"), "")
        self.assertEqual(self.shell("git mv docs/*.md guide/"), "")

    def test_redirected_history_is_not_a_product_but_a_generator_is(self):
        self.git("init", "-q")
        (self.root / "a.md").write_text(f"旧 {DOT} 行\n")
        (self.root / "build.py").write_text(
            "open('out.html', 'w').write('<p>a ' + chr(183) + ' b</p>')\n"
        )
        self.git("add", "-A")
        self.git("commit", "-qm", "init")
        (self.root / "a.md").write_text("新\n")
        self.assertEqual(self.shell("git show HEAD:a.md > old.md"), "")
        notice = self.shell(f"{sys.executable} build.py && git diff --stat")
        self.assertIn("out.html", notice)

    def test_background_pages_after_the_first_stop(self):
        self.background("python3 build.py", "b1")
        self.background("pnpm dev", "b2")
        both = [{"id": "b1", "type": "shell"}, {"id": "b2", "type": "shell"}]
        self.assertEqual(self.stop(background_tasks=both), {})
        (self.root / "late.html").write_text(f"<p>a {DOT} b</p>")
        self.shell("wc -c late.html")
        self.assertIn("late.html", self.stop(background_tasks=both[1:])["reason"])

    def test_dev_server_does_not_claim_what_the_user_saves(self):
        self.background("pnpm dev", "b")
        tasks = [{"id": "b", "type": "shell"}]
        self.assertEqual(self.stop(background_tasks=tasks), {})
        (self.root / "mine.md").write_text(f"用户 {DOT} 笔记\n")
        self.assertEqual(self.stop(background_tasks=tasks), {})
        self.assertEqual(self.stop(background_tasks=[]), {})

    def test_codex_late_report_after_stop(self):
        event = self.tool("Bash", {"command": "python3 build.py"})
        self.run_hook("pre", event)
        self.assertEqual(self.stop(turn_id="t"), {})
        (self.root / "late.html").write_text(f"<p>a {DOT} b</p>")
        self.assertIn("late.html", self.feedback(self.run_hook("post", event)))

    def test_parallel_agents_only_answer_for_their_own_shell_files(self):
        for bystander in ({"session": "other"}, {"agent_id": "two"}):
            with self.subTest(bystander):
                idle = self.tool("Bash", {"command": "pnpm test"}, **bystander)
                self.run_hook("pre", idle)
                name = f"beside-{next(iter(bystander))}.md"
                notice = self.shell(f"echo '甲 {DOT} 乙' > {name}", agent_id="one")
                self.assertIn(name, notice)
                self.assertEqual(self.run_hook("post", idle), {})
        self.assertEqual(self.stop("other"), {})
        self.assertEqual(self.stop(agent_id="two"), {})
        self.assertEqual(self.stop(agent_id="one")["decision"], "block")

    def test_block_budget_is_kept_per_agent(self):
        self.write(self.root / "a.md", f"甲 {DOT} 乙\n", agent_id="one")
        decisions = []
        for n in range(4):
            stop = self.stop(agent_id="one", stop_hook_active=n > 0)
            decisions.append(stop.get("decision"))
            self.assertEqual(self.stop(agent_id="two"), {})
        self.assertEqual(decisions, ["block"] * 3 + [None])

    def test_main_agent_waits_for_running_subagents(self):
        self.write(self.root / "a.md", f"甲 {DOT} 乙\n", agent_id="one")
        running = [{"id": "one", "type": "subagent"}]
        self.assertEqual(self.stop(background_tasks=running), {})
        self.assertEqual(self.stop(background_tasks=[])["decision"], "block")

    def test_outbound_command_forms(self):
        self.write(self.root / "site/vercel/p.html", f"<p>甲 {DOT} 乙</p>")
        body = f"甲 {DOT} 乙"
        denied = (
            f"gh pr create --title x --body 'use grep {body}'",
            f"gh -R a/b pr merge 1 --body '{body}'",
            f"gh api repos/a/b/issues -f body='{body}'",
            f"sed 's/x/{DOT}/' b.md > c.md; gh pr edit 1 --body-file c.md",
            "aws s3 sync site s3://b",
            "op run --env-file=.env -- aws s3 cp site/vercel/p.html s3://b/",
            "npx -y wrangler@latest pages deploy site",
            "cd site && vercel deploy --prod",
        )
        allowed = (
            f"gh api repos/a/b --jq '.a + \"{DOT}\" + .b'",
            f"LC_ALL=C grep -c '{DOT}' b.md; gh pr create --body-file b.md",
            f"sed 's/ {DOT} /，/' b.md > c.md; gh pr edit 1 --body-file c.md",
            f"sed -i '' 's/ {DOT} /，/' site/vercel/p.html",
            "vercel env ls",
            "wrangler tail",
            "git add site/vercel/p.html",
        )
        for command in denied:
            with self.subTest(denied=command):
                event = self.tool("Bash", {"command": command})
                self.assertNotEqual(self.denial(self.run_hook("pre", event)), "")
        for command in allowed:
            with self.subTest(allowed=command):
                event = self.tool("Bash", {"command": command})
                self.assertEqual(self.run_hook("pre", event), {})

    def test_less_common_spellings(self):
        self.assertIn(":1", self.write(self.root / "a.html", "<p>a &middot b</p>"))
        self.assertIn(":1", self.write(self.root / "a.css", 'p{content:"\\b7"}'))
        hangul = "<p>&#xB7A0; &#1830;</p>"
        self.assertEqual(self.write(self.root / "b.html", hangul), "")
        word = r"const r = /\b7z\b|\b7\d+/"
        self.assertEqual(self.write(self.root / "b.ts", word), "")
        event = self.tool("Bash", {"command": "python3 make.py a.xlsx"})
        self.run_hook("pre", event)
        with zipfile.ZipFile(self.root / "a.xlsx", "w") as package:
            sheet = f'<sheets><sheet name="一月 {DOT} 汇总" sheetId="1"/></sheets>'
            package.writestr("xl/workbook.xml", sheet)
        self.assertIn("一月", self.feedback(self.run_hook("post", event)))

    def test_grok_subagent_stop(self):
        self.write(self.root / "a.md", f"甲 {DOT} 乙\n", tool="write", session="g")
        stop = self.stop("g", agent_id="g", reason="end_turn")
        self.assertEqual(stop["decision"], "block")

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
