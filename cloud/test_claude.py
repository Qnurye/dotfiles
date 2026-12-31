import io
import os
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import claude

ROOT = Path(__file__).resolve().parent
PROFILE = (ROOT / "profile.toml").read_bytes()
REVISION = "7" * 40
MARK = chr(183)


class CloudBootstrapTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.project = self.home / "work"
        self.project.mkdir()
        self.cache = self.home / "cache"
        self.cache.mkdir()
        self.profile = PROFILE
        self.calls = []
        self.env = patch.dict(os.environ, HOME=str(self.home), TMPDIR=str(self.home))
        self.env.start()
        self.addCleanup(self.env.stop)
        self.temporary = patch.object(tempfile, "tempdir", str(self.home))
        self.temporary.start()
        self.addCleanup(self.temporary.stop)
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        self.fetch = patch.object(claude, "download", side_effect=self.read)
        self.fetch.start()
        self.addCleanup(self.fetch.stop)
        system = patch.object(claude.platform, "system", return_value="Test")
        system.start()
        self.addCleanup(system.stop)
        parser = patch.object(claude, "install_parser")
        parser.start()
        self.addCleanup(parser.stop)
        self.install_parser = parser

    def read(self, url, *_):
        self.calls.append(url)
        if url.startswith(claude.RAW + "/main/cloud/profile.toml?v="):
            return self.profile
        base = f"{claude.RAW}/{REVISION}/agents/hooks/"
        if url.startswith(base):
            return (
                ROOT.parent / "agents" / "hooks" / url.removeprefix(base)
            ).read_bytes()
        if url.startswith("https://registry.npmjs.org/"):
            raise AssertionError("The test should never need a live parser download")
        raise AssertionError(url)

    def hook(self, kind="SessionStart", session="session-1", **data):
        event = {
            "hook_event_name": kind,
            "session_id": session,
            "cwd": str(self.project),
            **data,
        }
        return claude.run(event, self.cache, REVISION)

    def write(self, path, body, key="tool"):
        call = {
            "tool_name": "Write",
            "tool_input": {"file_path": str(path), "content": body},
            "tool_use_id": key,
        }
        self.assertEqual(self.hook("PreToolUse", **call), {})
        path.write_text(body)
        return self.hook("PostToolUse", **call)

    def test_new_session_refreshes_but_resume_and_compaction_are_pinned(self):
        first = self.hook(source="startup")
        context = first["hookSpecificOutput"]["additionalContext"]
        self.assertIn("U+00B7", context)
        self.assertIn("routine-fire-payload", context)
        self.assertIn(claude.digest(PROFILE)[:12], context)
        self.assertTrue(first["hookSpecificOutput"]["reloadSkills"])
        self.assertIn("Ego Lite", context)
        self.assertIn("ego-browser skill", (self.home / ".claude/skills/ego-browser/SKILL.md").read_text())
        self.assertEqual(len(self.calls), 3)
        self.profile = PROFILE.replace(b"REST API", b"REST endpoints")
        second = self.hook(session="session-2", source="startup")
        self.assertNotEqual(first["systemMessage"], second["systemMessage"])
        self.assertIn(
            "REST endpoints", second["hookSpecificOutput"]["additionalContext"]
        )
        for source in ("resume", "compact", "clear"):
            self.assertEqual(self.hook(source=source), first)
        self.assertEqual(len(self.calls), 4)
        self.assertNotEqual(self.calls[0], self.calls[-1])
        self.assertEqual(list(self.project.iterdir()), [self.project / ".git"])

    def test_missing_or_rejected_profile_cannot_authorize_tools(self):
        with self.assertRaises(RuntimeError):
            self.hook(source="resume")
        for invalid in (
            b"",
            b"version = 3",
            PROFILE.replace(b"ban-middot", b"unknown"),
        ):
            self.profile = invalid
            with self.assertRaises((KeyError, ValueError)):
                self.hook()
            with self.assertRaises(FileNotFoundError):
                self.hook("PreToolUse", tool_name="Write")
        self.assertFalse((self.cache / REVISION / "sessions").exists())

    def test_only_managed_skills_change(self):
        skill = self.home / ".claude/skills/draw"
        self.profile = (
            PROFILE
            + b'draw = """---\nname: draw\ndescription: Draw\n---\nDraw one shape."""\n'
        )
        self.assertTrue(self.hook()["hookSpecificOutput"]["reloadSkills"])
        self.assertIn("Draw one shape", (skill / "SKILL.md").read_text())
        self.profile = PROFILE
        self.hook(session="session-2")
        self.assertFalse(skill.is_symlink())
        skill.mkdir()
        self.profile = PROFILE + b'draw = "---\\nname: draw\\n---\\n"\n'
        with self.assertRaises(ValueError):
            self.hook(session="session-3")
        self.assertTrue(skill.is_dir())
        self.assertEqual(list(skill.iterdir()), [])

    def test_invalid_skill_cannot_escape_its_directory(self):
        self.profile = PROFILE + b'"../elsewhere" = "---\\nname: bad\\n---\\n"\n'
        with self.assertRaises(ValueError):
            self.hook()

    @unittest.skipUnless(shutil.which("ast-grep"), "requires ast-grep")
    def test_swift_cleanup_preserves_user_comments_directives_and_string_literals(self):
        self.hook()
        path = self.project / "Shape.swift"
        original = (
            "// swift-tools-version: 6.0\n// Initialize kept to zero\nlet kept = 0\n"
        )
        path.write_text(original)
        keep = original + 'let example = """\n// Return color\nreturn color\n"""\n'
        keep += "// swiftlint:disable:next identifier_name\nlet i = 1\n"
        result = self.write(path, keep + "// Initialize count to zero\nvar count = 0\n")
        self.assertEqual(path.read_text(), keep + "var count = 0\n")
        self.assertIn("additionalContext", result["hookSpecificOutput"])

    @unittest.skipUnless(shutil.which("ast-grep"), "requires ast-grep")
    def test_both_hooks_report_the_same_edit_and_repair_unblocks_stop(self):
        self.hook()
        path = self.project / "Canvas.ts"
        notice = self.write(
            path,
            "// Initialize count to zero\nlet count = 0;\n"
            + f'let title = "Left {MARK} Right";\n',
        )
        context = notice["hookSpecificOutput"]["additionalContext"]
        self.assertIn("注释", context)
        self.assertIn("U+00B7", context)
        self.assertEqual(self.hook("Stop")["decision"], "block")
        self.write(path, path.read_text().replace(MARK, "/"), "repair")
        self.assertEqual(self.hook("Stop"), {})

    def test_tampered_hook_fails_before_execution(self):
        self.hook()
        checker = self.cache / REVISION / "ban-middot.py"
        checker.write_bytes(b"raise AssertionError()")
        with self.assertRaises(ValueError):
            self.hook("PreToolUse", tool_name="Bash", tool_input={"command": "true"})

    def test_disabled_hooks_do_not_fetch_or_modify_anything(self):
        self.profile = PROFILE.replace(b'["clean-comments", "ban-middot"]', b"[]")
        self.hook()
        path = self.project / "Shape.swift"
        original = "// Return shape\nreturn shape\n"
        self.assertEqual(self.write(path, original), {})
        self.assertEqual(path.read_text(), original)
        self.assertEqual(len(self.calls), 1)

    def test_github_publish_with_middot_is_denied(self):
        self.hook()
        event = self.hook(
            "PreToolUse",
            tool_name="Bash",
            tool_input={"command": f'gh pr comment 42 --body "A {MARK} B"'},
        )
        self.assertEqual(event["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_failed_download_does_not_reuse_another_sessions_profile(self):
        self.hook()
        with patch.object(claude, "download", side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                self.hook(session="new")
            with self.assertRaises(FileNotFoundError):
                self.hook("PreToolUse", session="new", tool_name="Bash")
            self.assertIn(
                "additionalContext", self.hook(source="resume")["hookSpecificOutput"]
            )

    def test_linux_parser_is_verified_before_use_and_reused(self):
        self.install_parser.stop()
        archive = io.BytesIO()
        payload = b"test parser"
        with tarfile.open(fileobj=archive, mode="w:gz") as tar:
            member = tarfile.TarInfo("package/ast-grep")
            member.size = len(payload)
            tar.addfile(member, io.BytesIO(payload))
        with (
            patch.object(claude.platform, "system", return_value="Linux"),
            patch.object(claude.platform, "machine", return_value="x86_64"),
            patch.object(claude, "download", return_value=archive.getvalue()) as fetch,
            patch.object(claude.subprocess, "run") as run,
        ):
            with self.assertRaises(ValueError):
                claude.install_parser(self.cache)
            run.assert_not_called()
            with patch.dict(
                claude.AST_GREP, {"x86_64": ("x64", claude.digest(payload))}
            ):
                claude.install_parser(self.cache)
                claude.install_parser(self.cache)
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(run.call_count, 2)


if __name__ == "__main__":
    unittest.main()
