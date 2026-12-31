import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from unittest.mock import patch


HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("guard", HERE / "guard.py")
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)
spec = importlib.util.spec_from_file_location("setup_agents", HERE.parents[1] / "agents/setup.py")
setup_agents = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup_agents)


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name) / "home"
        self.repo = self.home / "dotfiles"
        self.repo.mkdir(parents=True)
        self.source = self.repo / "AGENTS.md"
        self.source.write_text("original\n")
        self.target = self.home / "AGENTS.md"
        self.state = self.home / "state"
        self.watcher = guard.Guard(self.repo, self.home, self.state,
                                   settle=2, links={"AGENTS.md": "AGENTS.md"})

    def settle(self):
        self.watcher.scan(now=0)
        return self.watcher.scan(now=3)

    def test_atomic_editor_replacement_imports_and_preserves_both_versions(self):
        self.target.symlink_to(self.source)
        incoming = self.home / "editor.tmp"
        incoming.write_text("new instruction\n")
        os.replace(incoming, self.target)
        self.assertEqual(self.settle(), 0)
        self.assertTrue(self.target.is_symlink())
        self.assertEqual(self.source.read_text(), "new instruction\n")
        backups = [p.read_text() for p in (self.state / "backups").rglob("AGENTS.md")]
        self.assertCountEqual(backups, ["original\n", "new instruction\n"])

    def test_continuing_writes_reset_settling_window(self):
        self.target.write_text("part one")
        self.watcher.scan(now=0)
        self.target.write_text("part one and two")
        self.watcher.scan(now=1)
        self.watcher.scan(now=2)
        self.assertFalse(self.target.is_symlink())
        self.watcher.scan(now=4)
        self.assertTrue(self.target.is_symlink())
        self.assertEqual(self.source.read_text(), "part one and two")

    def test_missing_link_is_restored_without_changing_source(self):
        self.assertEqual(self.settle(), 0)
        self.assertTrue(self.target.is_symlink())
        self.assertEqual(self.source.read_text(), "original\n")

    def test_home_manager_intermediate_link_is_accepted(self):
        middle = self.home / "store-link"
        middle.symlink_to(self.source)
        self.target.symlink_to(middle)
        self.assertEqual(self.settle(), 0)
        self.assertEqual(os.readlink(self.target), str(middle))
        self.assertFalse(self.state.exists())

    def test_self_referential_link_is_repaired(self):
        self.target.symlink_to(self.target)
        self.assertEqual(self.settle(), 0)
        self.assertEqual(self.target.resolve(), self.source.resolve())
        self.assertEqual(self.source.read_text(), "original\n")

    def test_later_alias_wins_and_earlier_version_is_backed_up(self):
        other = self.home / "CLAUDE.md"
        self.target.write_text("newer")
        other.write_text("older")
        os.utime(self.target, ns=(20_000_000_000, 20_000_000_000))
        os.utime(other, ns=(10_000_000_000, 10_000_000_000))
        self.watcher.links["CLAUDE.md"] = "AGENTS.md"
        self.settle()
        self.assertEqual(self.source.read_text(), "newer")
        self.assertTrue(other.is_symlink())
        self.assertIn("older", [p.read_text() for p in (self.state / "backups").rglob("*.md")])

    def test_change_during_backup_defers_repair(self):
        self.target.write_text("first")
        original = self.watcher.backup

        def concurrent_write(*args):
            result = original(*args)
            self.target.write_text("still writing")
            return result

        with patch.object(self.watcher, "backup", side_effect=concurrent_write):
            self.settle()
        self.assertFalse(self.target.is_symlink())
        self.assertEqual(self.source.read_text(), "original\n")
        self.watcher.scan(now=4)
        self.watcher.scan(now=7)
        self.assertEqual(self.source.read_text(), "still writing")

    def test_repair_does_not_follow_parent_into_repository(self):
        (self.home / "skills").symlink_to(self.repo)
        self.watcher.links = {"skills/AGENTS.md": "AGENTS.md"}
        with self.assertLogs(guard.LOG, level="ERROR"):
            self.assertEqual(self.settle(), 1)
        self.assertFalse(self.source.is_symlink())
        self.assertEqual(self.source.read_text(), "original\n")

    def test_type_mismatch_preserves_source_and_replacement(self):
        self.target.mkdir()
        (self.target / "keep").write_text("directory content")
        with self.assertLogs(guard.LOG, level="ERROR"):
            self.assertEqual(self.settle(), 1)
        self.assertTrue(self.target.is_dir())
        self.assertFalse((self.state / "backups").exists())
        self.assertEqual(self.source.read_text(), "original\n")

    def test_directory_replacement_merges_without_deleting_source_files(self):
        source = self.repo / "skill"
        source.mkdir()
        (source / "keep").write_text("keep")
        (source / "edit").write_text("before")
        replacement = self.home / "skill"
        replacement.mkdir()
        (replacement / "edit").write_text("after")
        (replacement / "added").write_text("new")
        self.watcher.links = {"skill": "skill"}
        self.settle()
        self.assertTrue(replacement.is_symlink())
        self.assertEqual((source / "keep").read_text(), "keep")
        self.assertEqual((source / "edit").read_text(), "after")
        self.assertEqual((source / "added").read_text(), "new")

    def test_external_source_is_rejected(self):
        outside = self.home / "outside"
        outside.write_text("private")
        (self.repo / "escape").symlink_to(outside)
        self.target.write_text("overwrite")
        self.watcher.links = {"AGENTS.md": "escape"}
        with self.assertLogs(guard.LOG, level="ERROR"):
            self.assertEqual(self.settle(), 1)
        self.assertEqual(outside.read_text(), "private")

    def test_directory_symlink_rejection_does_not_partially_import(self):
        source = self.repo / "skill"
        source.mkdir()
        (source / "a").write_text("original")
        replacement = self.home / "skill"
        replacement.mkdir()
        (replacement / "a").write_text("changed")
        (replacement / "z").symlink_to(self.home)
        self.watcher.links = {"skill": "skill"}
        with self.assertLogs(guard.LOG, level="ERROR"):
            self.assertEqual(self.settle(), 1)
        self.assertEqual((source / "a").read_text(), "original")
        self.assertFalse(replacement.is_symlink())
        self.assertFalse((self.state / "backups").exists())
        self.assertEqual(self.watcher.scan(now=4), 0)

    def test_legacy_directory_with_links_to_its_source_can_be_migrated(self):
        source = self.repo / "fish"
        source.mkdir()
        (source / "config.fish").write_text("configuration")
        replacement = self.home / "fish"
        replacement.mkdir()
        (replacement / "config.fish").symlink_to(source / "config.fish")
        self.watcher.links = {"fish": "fish"}
        self.assertEqual(self.settle(), 0)
        self.assertTrue(replacement.is_symlink())
        self.assertFalse((source / "config.fish").is_symlink())
        self.assertEqual((source / "config.fish").read_text(), "configuration")

    def test_watch_process_repairs_in_background_and_stops(self):
        manifest = self.repo / "tools/symlink-guard/links.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text(json.dumps({"links": {"AGENTS.md": "AGENTS.md"}, "skills": [], "skillRoots": []}))
        process = subprocess.Popen([sys.executable, str(HERE / "guard.py"), "watch",
                                    "--repo", str(self.repo), "--home", str(self.home),
                                    "--settle", "0.05", "--interval", "0.02"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 5
            while not self.target.is_symlink() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(self.target.is_symlink())
            incoming = self.home / "new"
            incoming.write_text("from CLI")
            os.replace(incoming, self.target)
            while not self.target.is_symlink() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(self.target.is_symlink())
            self.assertEqual(self.source.read_text(), "from CLI")
        finally:
            process.terminate()
            process.wait(timeout=3)
        self.assertEqual(process.returncode, 0)


    def test_wait_time_covers_only_unsettled_links(self):
        self.assertIsNone(self.watcher.wait_time(now=0))
        self.target.write_text("replacement")
        self.watcher.scan(now=0)
        self.assertEqual(self.watcher.wait_time(now=0.5), 1.5)
        self.watcher.scan(now=2)
        self.assertIsNone(self.watcher.wait_time(now=2))

    def test_a_due_retry_with_new_content_waits_for_the_settling_window(self):
        self.target.mkdir()
        self.watcher.scan(now=0)
        with self.assertLogs(guard.LOG, level="ERROR"):
            self.watcher.scan(now=2)
        self.assertEqual(self.watcher.wait_time(now=2), 60)
        (self.target / "keep").write_text("changed")
        self.watcher.scan(now=62)
        self.assertEqual(self.watcher.wait_time(now=62), 2)

    def test_watch_sleeps_until_a_parent_folder_appears_or_is_replaced(self):
        manifest = self.repo / "tools/symlink-guard/links.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text(json.dumps({
            "links": {".client/deep/AGENTS.md": "AGENTS.md"}, "skills": [], "skillRoots": []}))
        target = self.home / ".client/deep/AGENTS.md"
        process = subprocess.Popen([sys.executable, str(HERE / "guard.py"), "watch",
                                    "--repo", str(self.repo), "--home", str(self.home),
                                    "--settle", "0.05", "--interval", "0.02"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def linked():
            deadline = time.monotonic() + 5
            while not target.is_symlink() and time.monotonic() < deadline:
                time.sleep(0.02)
            return target.is_symlink()

        def processor_seconds():
            used = subprocess.check_output(["ps", "-o", "cputime=", "-p", str(process.pid)], text=True)
            minutes, seconds = used.strip().rsplit(":", 1)
            return int(minutes.rsplit(":", 1)[-1]) * 60 + float(seconds)

        try:
            self.assertTrue(linked())
            (self.home / ".client").rename(self.home / "moved")
            self.assertTrue(linked())
            shutil.rmtree(self.home / ".client")
            target.parent.mkdir(parents=True)
            target.write_text("written by a client")
            self.assertTrue(linked())
            self.assertEqual(self.source.read_text(), "written by a client")
            time.sleep(0.3)
            before = processor_seconds()
            time.sleep(1)
            self.assertLessEqual(processor_seconds() - before, 0.01)
        finally:
            process.terminate()
            process.wait(timeout=3)
        self.assertEqual(process.returncode, 0)

    def test_watch_links_new_pstack_skills_and_prunes_removed_ones(self):
        manifest = self.repo / "tools/symlink-guard/links.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text(json.dumps({"links": {}, "skills": [], "skillRoots": [".claude/skills"]}))
        skills = self.repo / "agents/pstack/skills"
        (skills / "kept").mkdir(parents=True)
        (skills / "kept/SKILL.md").write_text("kept")
        roots = self.home / ".claude/skills"
        roots.mkdir(parents=True)
        (roots / "stale").symlink_to(skills / "stale")
        (roots / "foreign").symlink_to(self.home / "elsewhere")
        process = subprocess.Popen([sys.executable, str(HERE / "guard.py"), "watch",
                                    "--repo", str(self.repo), "--home", str(self.home),
                                    "--settle", "0.05", "--interval", "0.02"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def wait_for(condition):
            deadline = time.monotonic() + 5
            while not condition() and time.monotonic() < deadline:
                time.sleep(0.02)
            return condition()

        try:
            self.assertTrue(wait_for(lambda: (roots / "kept/SKILL.md").exists()))
            self.assertFalse(os.path.lexists(roots / "stale"))
            (skills / "fresh").mkdir()
            (skills / "fresh/SKILL.md").write_text("fresh")
            self.assertTrue(wait_for(lambda: (roots / "fresh/SKILL.md").exists()))
            shutil.rmtree(skills / "kept")
            self.assertTrue(wait_for(lambda: not os.path.lexists(roots / "kept")))
            self.assertTrue((roots / "foreign").is_symlink())
        finally:
            process.terminate()
            process.wait(timeout=3)
        self.assertEqual(process.returncode, 0)


class SetupTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name)
        self.repo = self.home / "dotfiles"
        shutil.copytree(HERE, self.repo / "tools/symlink-guard",
                        ignore=shutil.ignore_patterns("__pycache__"))
        self.shared = self.repo / "agents/skills"
        self.shared.mkdir(parents=True)
        for name in ["heydeer-pr", "pr", "r2-upload-html", ".system", "synced"]:
            (self.shared / name).mkdir()
            (self.shared / name / "SKILL.md").write_text(name)
        shutil.copytree(HERE.parents[1] / "agents/policies", self.repo / "agents/policies")
        self.setup = setup_agents.Setup(self.repo, self.home)

    def test_browser_defaults_preserve_other_tools_and_disabled_skills(self):
        claude = self.home / ".claude.json"
        grok = self.home / ".grok/config.toml"
        codex = self.home / ".codex/config.toml"
        codex.parent.mkdir()
        codex.write_text(
            '[mcp_servers.node_repl]\ncommand = "node"\nenv_vars = ["BROWSER_USE_PIPE", "OTHER"]\n'
            '[mcp_servers.node_repl.env]\nBROWSER_USE_AVAILABLE_BACKENDS = "chrome"\n'
            'SKY_CUA_SERVICE_PATH = "desktop"\nSKY_ENABLE_AUDIO = "1"\n'
            """NODE_REPL_TRUSTED_SERVICES = '{"browser":"path","sky":"other"}'\n"""
            '[plugins."pdf@openai-primary-runtime"]\nenabled = true\n'
            '[mcp_servers.ego-browser]\ncommand = "ego-browser-mcp"\n')
        grok.parent.mkdir()
        grok.write_text('[ui]\nyolo = true\n[skills]\ndisabled = ["old"]\n')
        claude.write_text('{"claudeInChromeDefaultEnabled":true,"mcpServers":{"other":{}}}')
        with patch.object(sys, "path", [str(HERE.parents[1] / "tools/agent-config"), *sys.path]):
            self.setup.configure_browser()
            self.setup.configure_browser()
        self.assertEqual(json.loads(claude.read_text()), {
            "claudeInChromeDefaultEnabled": False, "mcpServers": {"other": {}}})
        config = tomllib.loads(codex.read_text())
        self.assertTrue(config["plugins"]["pdf@openai-primary-runtime"]["enabled"])
        for name in ("chrome", "browser", "computer-use", "unified-computer-use"):
            self.assertFalse(config["plugins"][name + "@openai-bundled"]["enabled"])
        servers = config["mcp_servers"]
        self.assertEqual(servers["ego-browser"]["command"], "ego-browser-mcp")
        self.assertEqual(servers["node_repl"], {"command": "node", "env_vars": ["OTHER"], "env": {
            "SKY_ENABLE_AUDIO": "1", "NODE_REPL_TRUSTED_SERVICES": '{"sky": "other"}'}})
        data = tomllib.loads(grok.read_text())
        self.assertTrue(data["ui"]["yolo"])
        self.assertCountEqual(data["skills"]["disabled"], [
            "old", "computer-use", "built-in-browser", "chrome-browser", "claude-in-chrome", "browser-use"])

    def test_legacy_roots_detach_without_losing_runtime_skills(self):
        for relative in [".claude/skills", ".codex/skills", ".agents/skills", ".gemini/skills"]:
            root = self.home / relative
            root.parent.mkdir()
            root.symlink_to(self.shared if relative == ".claude/skills" else self.home / ".claude/skills")
        self.setup.migrate_skills()
        self.setup.migrate_skills()
        self.assertEqual((self.home / ".codex/skills/.system/SKILL.md").read_text(), ".system")
        self.assertEqual((self.home / ".claude/skills/synced/SKILL.md").read_text(), "synced")
        for relative in [".claude/skills", ".codex/skills", ".agents/skills", ".gemini/skills"]:
            self.assertFalse((self.home / relative).is_symlink())
        self.assertFalse((self.home / ".claude/skills/.system").exists())
        self.assertFalse((self.home / ".codex/skills/synced").exists())
        self.assertFalse((self.shared / ".system").exists())

    def test_retired_links_are_archived_only_when_they_point_at_the_repository(self):
        source = self.repo / "agents/pstack/models.md"
        source.parent.mkdir(parents=True)
        source.write_text("models")
        rules = self.home / ".claude/rules"
        rules.mkdir(parents=True)
        (rules / "pstack-models.md").symlink_to(source)
        (rules / "custom.md").symlink_to(source)
        self.setup.retire_links()
        self.setup.retire_links()
        self.assertFalse(os.path.lexists(rules / "pstack-models.md"))
        self.assertTrue((rules / "custom.md").is_symlink())
        self.assertTrue((self.setup.archive / ".claude/rules/pstack-models.md").is_symlink())
        self.assertEqual(source.read_text(), "models")

    def test_codex_rules_folder_link_replaces_the_retired_file_link(self):
        rules = self.home / ".codex/rules"
        rules.mkdir(parents=True)
        (rules / "default.rules").write_text("local\n")
        (rules / "dotfiles.rules").symlink_to(self.repo / "agents/codex.rules")
        source = self.repo / "agents/codex-rules"
        source.mkdir(parents=True)
        (source / "dotfiles.rules").write_text("shared\n")
        self.setup.retire_links()
        watcher = guard.Guard(self.repo, self.home, self.home / "state", settle=0,
                              links={".codex/rules": "agents/codex-rules"})
        watcher.scan(now=0)
        self.assertEqual(watcher.scan(now=1), 0)
        self.assertTrue(rules.is_symlink())
        self.assertEqual((rules / "default.rules").read_text(), "local\n")
        self.assertEqual((rules / "dotfiles.rules").read_text(), "shared\n")
        self.setup.retire_links()
        self.assertEqual((rules / "dotfiles.rules").read_text(), "shared\n")

    def test_link_preparation_converts_a_real_codex_rules_folder_without_the_watcher(self):
        shutil.copytree(HERE.parents[1] / "tools/agent-config", self.repo / "tools/agent-config",
                        ignore=shutil.ignore_patterns("__pycache__", "node_modules"))
        source = self.repo / "agents/codex-rules"
        source.mkdir(parents=True)
        (source / "dotfiles.rules").write_text("shared\n")
        rules = self.home / ".codex/rules"
        rules.mkdir(parents=True)
        (rules / "default.rules").write_text("local\n")
        (rules / "dotfiles.rules").symlink_to(self.repo / "agents/codex.rules")
        preferences = self.repo / "agents/preferences"
        preferences.mkdir()
        (preferences / "codex-mcp.toml").write_text('[mcp_servers.bad]\nurl = "http://insecure"\n')
        command = [sys.executable, HERE.parents[1] / "agents/setup.py", "--prepare-links-only",
                   "--repo", self.repo, "--home", self.home]
        self.assertNotEqual(subprocess.run(command, capture_output=True).returncode, 0)
        self.assertTrue(rules.is_symlink())
        self.assertEqual(rules.resolve(), source.resolve())
        self.assertEqual((rules / "default.rules").read_text(), "local\n")
        self.assertEqual((rules / "dotfiles.rules").read_text(), "shared\n")
        (preferences / "codex-mcp.toml").unlink()
        self.assertEqual(subprocess.run(command, capture_output=True).returncode, 0)
        self.assertTrue(rules.is_symlink())

    def test_retired_link_path_holding_user_content_is_kept(self):
        rules = self.home / ".claude/rules"
        rules.mkdir(parents=True)
        (rules / "pstack-models.md").write_text("mine")
        self.setup.retire_links()
        self.assertEqual((rules / "pstack-models.md").read_text(), "mine")

    def test_cleanup_removes_only_retired_integrations_and_plugins(self):
        original = {"mcpServers": {"codegraph": {}, "context7": {}, "keep": {}},
                    "projects": {str(self.repo): {"disabledMcpServers": ["context7", "keep"]}},
                    "hooks": {"PreToolUse": [{"hooks": [{"command": "~/.claude/hooks/rtk-rewrite.sh"}]}]},
                    "unrelated": "preserve"}
        (self.home / ".claude.json").write_text(json.dumps(original))
        registry = self.home / ".claude/plugins/installed_plugins.json"
        registry.parent.mkdir(parents=True)
        registry.write_text(json.dumps({"version": 2, "plugins": {
            "context7@claude-plugins-official": [], "worktrunk@worktrunk": []}}))
        self.setup.clean_integrations()
        self.setup.uninstall_plugins()
        result = json.loads((self.home / ".claude.json").read_text())
        self.assertEqual(result["mcpServers"], {"keep": {}})
        self.assertEqual(result["projects"][str(self.repo)]["disabledMcpServers"], ["keep"])
        self.assertEqual(result["unrelated"], "preserve")
        self.assertEqual(result["hooks"], {})
        self.assertEqual(json.loads(registry.read_text())["plugins"], {"worktrunk@worktrunk": []})
        self.assertTrue((self.setup.archive / ".claude.json").exists())

    def test_editor_plugin_policy_preserves_project_installations(self):
        project = self.repo / ".claude/settings.json"
        project.parent.mkdir()
        project.write_text('{"enabledPlugins":{"test@example":true}}')
        registry = self.home / ".claude/plugins/installed_plugins.json"
        registry.parent.mkdir(parents=True)
        local = {"scope": "project", "projectPath": str(self.repo)}
        registry.write_text(json.dumps({"plugins": {"test@example": [local, {"scope": "user"}]}}))
        cache = registry.parent / "cache/example/test"
        cache.mkdir(parents=True)
        setup_agents.Setup(self.repo, self.home, user_plugins_only=True).uninstall_plugins()
        self.assertEqual(json.loads(registry.read_text())["plugins"]["test@example"], [local])
        self.assertEqual(project.read_text(), '{"enabledPlugins":{"test@example":true}}')
        self.assertTrue(cache.exists())

    def test_existing_codex_hooks_keep_custom_handlers_and_remove_retired_hooks(self):
        source = self.repo / "agents/codex-hooks.json"
        source.write_text('{"hooks": {}}')
        native = self.home / ".codex/hooks.json"
        native.parent.mkdir()
        native.write_text(json.dumps({"hooks": {
            "Stop": [{"hooks": [{"command": "custom-notify"}, {"command": "'/old/codex-plain-hook'"}]}],
            "PreToolUse": [{"hooks": [{"command": "~/dotfiles/agents/hooks/block-destructive-git.sh"}]}],
        }}))
        self.setup.prepare_codex_hooks()
        self.setup.prepare_codex_hooks()
        data = json.loads(native.read_text())
        self.assertEqual(data["hooks"], {"Stop": [{"hooks": [{"command": "custom-notify"}]}]})
        self.assertEqual(native.read_bytes(), source.read_bytes())

    def write_codex_hooks(self, source_data, native_data):
        source = self.repo / "agents/codex-hooks.json"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(json.dumps(source_data))
        native = self.home / ".codex/hooks.json"
        native.parent.mkdir(exist_ok=True)
        native.write_text(json.dumps(native_data))
        return source, native

    def repo_codex_hooks(self):
        data = json.loads((HERE.parents[1] / "agents/codex-hooks.json").read_text())
        otty, overlay = data["hooks"]["SessionStart"]
        self.assertTrue(otty["_otty"])
        self.assertIn("/agents/hooks/session-overlay.py", overlay["hooks"][0]["command"])
        return data, otty, overlay

    def test_stale_codex_hooks_gain_overlay_handler_after_otty(self):
        data, otty, overlay = self.repo_codex_hooks()
        custom = {"hooks": [{"command": "custom-notify"}]}
        stale = json.loads(json.dumps(data))
        stale["hooks"]["SessionStart"] = [otty]
        stale["hooks"]["Stop"].append(custom)
        source, native = self.write_codex_hooks(data, stale)
        self.setup.prepare_codex_hooks()
        result = json.loads(native.read_text())
        self.assertEqual(result["hooks"]["SessionStart"], [otty, overlay])
        self.assertEqual(result["hooks"]["Stop"][-1], custom)
        self.assertEqual(native.read_bytes(), source.read_bytes())
        self.setup.prepare_codex_hooks()
        self.assertEqual(json.loads(native.read_text()), result)

    def test_repeated_codex_migration_keeps_overlay_position_once(self):
        data, otty, overlay = self.repo_codex_hooks()
        handler = overlay["hooks"][0]
        outdated = {"type": "command", "command": handler["command"]}
        stale = json.loads(json.dumps(data))
        stale["hooks"]["SessionStart"] = [
            otty,
            {"hooks": [{"command": "custom-start"}, outdated]},
            {"hooks": [handler]},
            {"matcher": "startup", "hooks": [outdated, {"command": "custom-startup"}]},
        ]
        source, native = self.write_codex_hooks(data, stale)
        for _ in range(3):
            self.setup.prepare_codex_hooks()
            self.assertEqual(json.loads(native.read_text())["hooks"]["SessionStart"], [
                otty,
                {"hooks": [{"command": "custom-start"}, handler]},
                {"matcher": "startup", "hooks": [{"command": "custom-startup"}]},
            ])
            self.assertEqual(native.read_bytes(), source.read_bytes())

    def test_codex_overlay_handler_is_removed_when_source_rolls_back(self):
        data, otty, overlay = self.repo_codex_hooks()
        rolled_back = json.loads(json.dumps(data))
        rolled_back["hooks"]["SessionStart"] = [otty]
        custom = {"hooks": [{"command": "custom-start"}, overlay["hooks"][0]]}
        source, native = self.write_codex_hooks(rolled_back, {"hooks": {
            "SessionStart": [otty, overlay, custom],
            "Stop": [{"hooks": [{"command": "custom-notify"}]}],
        }})
        self.setup.prepare_codex_hooks()
        self.setup.prepare_codex_hooks()
        self.assertEqual(json.loads(native.read_text())["hooks"], {
            "SessionStart": [otty, {"hooks": [{"command": "custom-start"}]}],
            "Stop": [{"hooks": [{"command": "custom-notify"}]}],
        })
        self.assertEqual(native.read_bytes(), source.read_bytes())
        source, native = self.write_codex_hooks({"hooks": {}}, {"hooks": {"SessionStart": [overlay]}})
        self.setup.prepare_codex_hooks()
        self.assertEqual(json.loads(native.read_text()), {"hooks": {}})

    def test_codex_plugin_policy_preserves_settings_and_is_repeatable(self):
        root = self.home / ".codex"
        cached = root / "plugins/cache/third-party/unwanted"
        cached.mkdir(parents=True)
        path = root / "config.toml"
        path.write_text('model = "test"\n[plugins."computer-use@openai-bundled"]\nenabled = true\n'
                        '[plugins."unified-computer-use@openai-bundled"]\nenabled = true\n'
                        '[plugins."browser@openai-bundled"]\nenabled = true # local preference\n'
                        '[mcp_servers.example]\nenabled = true\n')
        self.setup.configure_codex_plugins()
        content = path.read_text()
        data = tomllib.loads(content)
        self.assertFalse(data["plugins"]["computer-use@openai-bundled"]["enabled"])
        self.assertFalse(data["plugins"]["unified-computer-use@openai-bundled"]["enabled"])
        self.assertFalse(data["plugins"]["browser@openai-bundled"]["enabled"])
        self.assertFalse(data["plugins"]["unwanted@third-party"]["enabled"])
        self.assertTrue(data["mcp_servers"]["example"]["enabled"])
        self.assertFalse(cached.exists())
        self.setup.configure_codex_plugins()
        self.assertEqual(path.read_text(), content)

    def test_plugins_enabled_in_other_projects_are_preserved(self):
        project = self.home / "notes"
        settings = project / ".claude/settings.json"
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({"enabledPlugins": {
            "obsidian@obsidian-skills": True, "context7@claude-plugins-official": True}}))
        registry = self.home / ".claude/plugins/installed_plugins.json"
        registry.parent.mkdir(parents=True)
        registry.write_text(json.dumps({"plugins": {
            "obsidian@obsidian-skills": [{"scope": "project", "projectPath": str(project)}],
            "context7@claude-plugins-official": []}}))
        setup = setup_agents.Setup(self.repo, self.home)
        setup.clean_integrations()
        setup.uninstall_plugins()
        self.assertIn("obsidian@obsidian-skills", json.loads(registry.read_text())["plugins"])
        self.assertNotIn("context7@claude-plugins-official", json.loads(registry.read_text())["plugins"])
        self.assertEqual(json.loads(settings.read_text())["enabledPlugins"], {"obsidian@obsidian-skills": True})
        self.assertIn("obsidian@obsidian-skills", setup.allowed_plugins("claude"))


if __name__ == "__main__":
    unittest.main()
