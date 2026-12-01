import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("sync_upstream", HERE / "sync-upstream.py")
sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync)

CONTRACT = "# Poteto mode\n\n## Delegation\n\nRoute by seats.\n"
SKILL = "line one\nline two\nline three\nline four\nline five\n"


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        config = root / "gitconfig"
        config.write_text("[user]\n\tname = Test\n\temail = test@example.com\n[commit]\n\tgpgsign = false\n"
                          "[init]\n\tdefaultBranch = main\n")
        self.env = {"GIT_CONFIG_GLOBAL": str(config), "GIT_CONFIG_NOSYSTEM": "1"}
        self.saved = {key: os.environ.get(key) for key in self.env}
        os.environ.update(self.env)
        self.addCleanup(self.restore_env)
        self.upstream = root / "upstream"
        self.write_upstream({"skills/poteto-mode/SKILL.md": CONTRACT, "skills/demo/SKILL.md": SKILL,
                             "skills/gone/SKILL.md": SKILL, "LICENSE": "MIT\n"})
        self.base = self.commit_upstream("base")
        self.cache = root / "cache"
        subprocess.run(["git", "clone", "--bare", "--quiet", str(self.upstream), str(self.cache)], check=True)
        self.local = root / "local"
        shutil.copytree(self.upstream, self.local, ignore=shutil.ignore_patterns(".git"))

    def restore_env(self):
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def write_upstream(self, files):
        for path, text in files.items():
            target = self.upstream / path
            if text is None:
                target.unlink()
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)

    def commit_upstream(self, message):
        if not (self.upstream / ".git").exists():
            git(self.upstream, "init", "--quiet")
        git(self.upstream, "add", "-A")
        git(self.upstream, "commit", "--quiet", "-m", message)
        return git(self.upstream, "rev-parse", "HEAD")

    def advance(self, files):
        self.write_upstream(files)
        head = self.commit_upstream("next")
        git(self.cache, "fetch", "--quiet", str(self.upstream), "+HEAD:refs/heads/upstream")
        return head

    def merged(self, files):
        head = self.advance(files)
        report = sync.Report(self.base, head)
        sync.merge(self.cache, self.base, head, self.local, report)
        sync.scan_delta(self.cache, self.base, head, report)
        sync.check_invariants(self.local, report)
        return report

    def test_untouched_file_takes_upstream_version(self):
        report = self.merged({"skills/demo/SKILL.md": SKILL.replace("two", "2")})
        self.assertEqual((self.local / "skills/demo/SKILL.md").read_text(), SKILL.replace("two", "2"))
        self.assertEqual(report.outcome(), "clean")

    def test_local_edits_survive_a_separate_upstream_edit(self):
        (self.local / "skills/demo/SKILL.md").write_text(SKILL.replace("five", "5 local"))
        report = self.merged({"skills/demo/SKILL.md": SKILL.replace("one", "1 upstream")})
        text = (self.local / "skills/demo/SKILL.md").read_text()
        self.assertIn("1 upstream", text)
        self.assertIn("5 local", text)
        self.assertEqual(report.outcome(), "clean")

    def test_overlapping_edits_block_with_markers(self):
        (self.local / "skills/demo/SKILL.md").write_text(SKILL.replace("three", "local three"))
        report = self.merged({"skills/demo/SKILL.md": SKILL.replace("three", "upstream three")})
        self.assertEqual(report.outcome(), "blocked")
        self.assertIn("<<<<<<< local", (self.local / "skills/demo/SKILL.md").read_text())

    def test_upstream_deleting_a_localized_file_blocks(self):
        (self.local / "skills/gone/SKILL.md").write_text("localized\n")
        report = self.merged({"skills/gone/SKILL.md": None})
        self.assertIn("conflict", report.findings)
        self.assertTrue((self.local / "skills/gone/SKILL.md").exists())

    def test_upstream_changing_a_locally_removed_file_blocks(self):
        (self.local / "skills/gone/SKILL.md").unlink()
        report = self.merged({"skills/gone/SKILL.md": SKILL + "more\n"})
        self.assertIn("conflict", report.findings)
        self.assertFalse((self.local / "skills/gone/SKILL.md").exists())

    def test_cursor_only_wording_and_direct_launch_are_caught(self):
        report = self.merged({"skills/demo/SKILL.md": SKILL + "Write ~/.cursor/rules/x.mdc\nRun `claude -p` now\n"})
        self.assertIn("cursor-only", report.findings)
        self.assertIn("direct-launch", report.findings)
        self.assertEqual(report.outcome(), "blocked")

    def test_lost_delegation_contract_blocks(self):
        report = self.merged({"skills/poteto-mode/SKILL.md": "# Poteto mode\n\n## Subagents\n"})
        self.assertIn("invariant", report.findings)

    def test_dependency_and_missing_executable_need_review(self):
        report = self.merged({
            "skills/demo/scripts/package.json": json.dumps({"devDependencies": {"left-pad": "1.0.0"}}),
            "skills/demo/scripts/run.ts": 'spawn("definitely-not-installed-tool", [])\n',
        })
        self.assertIn("dependency", report.findings)
        self.assertIn("missing-executable", report.findings)
        self.assertEqual(report.outcome(), "review")

    def test_new_skill_colliding_with_shared_skill_blocks(self):
        repo = Path(self.temporary.name) / "repo"
        (repo / "tools/symlink-guard").mkdir(parents=True)
        (repo / "tools/symlink-guard/links.json").write_text(json.dumps({"skills": ["pr"]}))
        head = self.advance({"skills/pr/SKILL.md": SKILL})
        report = sync.Report(self.base, head)
        sync.check_skills(self.cache, self.base, head, repo, self.local, report)
        self.assertIn("new-skill", report.findings)
        self.assertIn("collision", report.findings)


class LandTests(unittest.TestCase):
    def test_clean_merge_fast_forwards_main_and_records_the_revision(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            config = root / "gitconfig"
            config.write_text("[user]\n\tname = T\n\temail = t@example.com\n[commit]\n\tgpgsign = false\n"
                              "[init]\n\tdefaultBranch = main\n")
            env = dict(os.environ, GIT_CONFIG_GLOBAL=str(config), GIT_CONFIG_NOSYSTEM="1",
                       XDG_CACHE_HOME=str(root / "cache"), XDG_STATE_HOME=str(root / "state"))
            bin_dir = root / "bin"
            bin_dir.mkdir()
            (bin_dir / "wt").write_text("#!/bin/sh\ngit add -A && git commit --quiet -m 'chore(pstack): sync upstream'\n")
            (bin_dir / "wt").chmod(0o755)
            env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"

            upstream = root / "upstream"
            (upstream / "skills/poteto-mode").mkdir(parents=True)
            (upstream / "skills/poteto-mode/SKILL.md").write_text(CONTRACT)
            (upstream / "skills/demo").mkdir()
            (upstream / "skills/demo/SKILL.md").write_text(SKILL)
            run = lambda cwd, *a: subprocess.run(a, cwd=cwd, env=env, check=True, capture_output=True, text=True)
            run(upstream, "git", "init", "--quiet")
            run(upstream, "git", "add", "-A")
            run(upstream, "git", "commit", "--quiet", "-m", "base")
            base = run(upstream, "git", "rev-parse", "HEAD").stdout.strip()

            repo = root / "dotfiles"
            pstack = repo / "agents/pstack"
            shutil.copytree(upstream, pstack, ignore=shutil.ignore_patterns(".git"))
            shutil.copy(HERE / "sync-upstream.py", pstack / "sync-upstream.py")
            (pstack / "upstream-rev").write_text(base + "\n")
            guard = repo / "tools/symlink-guard"
            guard.mkdir(parents=True)
            (guard / "links.json").write_text(json.dumps({"links": {}, "skillRoots": [], "skills": []}))
            for name in ("test_neutrality.py", "test_guard.py"):
                (guard / name).write_text("import unittest\n\n\nclass T(unittest.TestCase):\n"
                                          "    def test_ok(self):\n        pass\n")
            run(repo, "git", "init", "--quiet")
            run(repo, "git", "add", "-A")
            run(repo, "git", "commit", "--quiet", "-m", "init")

            (upstream / "skills/demo/SKILL.md").write_text(SKILL + "six\n")
            run(upstream, "git", "commit", "--quiet", "-am", "next")
            head = run(upstream, "git", "rev-parse", "HEAD").stdout.strip()

            result = subprocess.run([sys.executable, str(pstack / "sync-upstream.py"), "--remote", str(upstream)],
                                    cwd=repo, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual((pstack / "upstream-rev").read_text().strip(), head)
            self.assertIn("six", (pstack / "skills/demo/SKILL.md").read_text())
            self.assertEqual(run(repo, "git", "status", "--porcelain").stdout, "")
            self.assertFalse((repo / sync.WORKTREE).exists())


if __name__ == "__main__":
    unittest.main()
