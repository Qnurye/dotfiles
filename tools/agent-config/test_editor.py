import json
import os
import shutil
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from catalog import Catalog, HOOK_FILES, MANIFEST, PROMPT, pretty
from gitops import changes, commit, run
from native import PREFERENCES, apply_codex_mcp, apply_preferences, preferences, update_native

SOURCE = Path(__file__).resolve().parents[2]
SCOPED_MCP = """[mcp_servers.posthog]
url = "https://mcp.posthog.com/mcp?readonly=true"
scopes = ["openid", "group.product_analytics:read"]
"""


class EditorTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.repo, self.home = root / "repo", root / "home"
        self.repo.mkdir()
        self.home.mkdir()
        shutil.copytree(
            SOURCE / "agents",
            self.repo / "agents",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        for path in [MANIFEST, "editors/zed/settings.json"]:
            dest = self.repo / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(SOURCE / path, dest)
        self.cat = Catalog(self.repo, self.home)

    def test_project_files_excluded_from_catalog_and_git(self):
        run(self.repo, "git", "init", "-q")
        run(self.repo, "git", "add", ".")
        tree = run(self.repo, "git", "write-tree").stdout.strip()
        seed = run(
            self.repo,
            "git",
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.com",
            "commit-tree",
            tree,
            "-m",
            "fixture",
        ).stdout.strip()
        run(self.repo, "git", "update-ref", "HEAD", seed)
        paths = [
            "AGENTS.md",
            ".claude/skills/project-only/SKILL.md",
            ".claude/agents/helper.md",
            ".claude/settings.json",
            ".codex/config.toml",
        ]
        for path in paths:
            file = self.repo / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("project config")
            with self.assertRaises(ValueError):
                self.cat.read(path)
        self.assertIn(PROMPT, self.cat.items())
        self.assertEqual(changes(self.cat), [])

    def test_scope_and_native_formats(self):
        doc = self.cat.create("Codex", "Skills", "only-codex")
        self.assertEqual(
            (self.home / ".codex/skills/only-codex/SKILL.md").resolve(),
            self.repo / doc["id"],
        )
        self.assertFalse((self.home / ".agents/skills/only-codex").exists())
        self.cat.create("Universal", "Skills", "shared-skill")
        self.assertTrue(
            (self.home / ".gemini/config/skills/shared-skill/SKILL.md").is_file()
        )
        prompt = self.cat.create("Codex", "Instructions", "instructions")
        self.cat.save(prompt["id"], prompt["version"], "Codex only")
        self.assertEqual((self.home / ".codex/AGENTS.md").read_text(), "Codex only")
        self.assertNotEqual((self.repo / PROMPT).read_text(), "Codex only")
        hook = self.cat.create("Universal", "Hooks", "report")
        self.cat.save(
            hook["id"],
            hook["version"],
            json.dumps({"event": "UserPromptSubmit", "command": "echo ok"}),
        )
        agy = json.loads((self.repo / "agents/antigravity-hooks.json").read_text())
        self.assertEqual(
            agy["agent-config-report"]["PreInvocation"][0]["command"], "echo ok"
        )
        self.assertIn("_otty", agy)
        self.cat.create("Universal", "Agents", "reviewer")
        self.assertTrue((self.repo / "agents/agents/reviewer.md").exists())
        self.assertTrue((self.home / ".codex/agents/reviewer.toml").is_file())
        self.assertTrue((self.home / ".gemini/config/agents/reviewer.md").is_file())

    def test_session_start_hooks_survive_native_and_shared_edits(self):
        def session_start():
            claude, codex, agy = (
                json.loads((self.repo / rel).read_text()) for rel in HOOK_FILES.values()
            )
            return [
                claude["hooks"]["SessionStart"],
                codex["hooks"]["SessionStart"],
                agy["session-overlay"],
            ]

        command = 'python3 "$HOME/dotfiles/agents/hooks/session-overlay.py" '
        expected = session_start()
        for harness, groups in zip(["claude", "codex"], expected):
            self.assertTrue(groups[0]["_otty"])
            self.assertEqual(
                groups[1],
                {
                    "hooks": [
                        {"type": "command", "command": command + harness, "timeout": 5}
                    ]
                },
            )
        self.assertEqual(
            expected[2],
            {
                "SessionStart": [
                    {"type": "command", "command": command + "antigravity", "timeout": 5}
                ]
            },
        )
        for rel in HOOK_FILES.values():
            doc = self.cat.read(rel)
            self.cat.save(rel, doc["version"], pretty(json.loads(doc["text"])))
        self.assertEqual(session_start(), expected)
        hook = self.cat.create("Universal", "Hooks", "notify")
        self.cat.save(
            hook["id"],
            hook["version"],
            json.dumps({"event": "UserPromptSubmit", "command": "echo ok"}),
        )
        hook = self.cat.read(hook["id"])
        self.cat.save(
            hook["id"],
            hook["version"],
            json.dumps({"event": "Stop", "command": "echo done"}),
        )
        self.assertEqual(session_start(), expected)
        agy = json.loads((self.repo / HOOK_FILES["Antigravity"]).read_text())
        self.assertEqual(agy["agent-config-notify"]["Stop"][0]["command"], "echo done")

    @patch("catalog.plugins", return_value=[])
    def test_plugin_panel_changes_only_selected_client(self, _plugins):
        policy = self.repo / "agents/claude-settings.json"
        original = json.loads(policy.read_text())
        other = (self.repo / "agents/policies/codex.json").read_bytes()
        panel = self.cat.read("panel:Claude Code")
        value = json.loads(panel["text"])
        value["keep"].append("example@test")
        value["states"]["example@test"] = True
        saved = self.cat.save(panel["id"], panel["version"], json.dumps(value))
        current = json.loads(policy.read_text())
        self.assertTrue(current["enabledPlugins"].pop("example@test"))
        self.assertEqual(current, original)
        self.assertEqual(json.loads(saved["text"]), value)
        _plugins.assert_not_called()
        self.assertEqual((self.repo / "agents/policies/codex.json").read_bytes(), other)
        with self.assertRaises(ValueError):
            self.cat.save(panel["id"], panel["version"], panel["text"])
        with self.assertRaises(ValueError):
            self.cat.save(saved["id"], saved["version"], "[]")

    def test_conflict_and_preferences(self):
        view = self.cat.read(PROMPT)
        self.cat.save(PROMPT, view["version"], "external")
        with self.assertRaises(ValueError):
            self.cat.save(PROMPT, view["version"], "stale")
        native = self.home / ".codex/config.toml"
        native.parent.mkdir()
        native.write_text('model = "old"\n[private]\nkey = "local-only"\n')
        item = self.cat.read("agents/preferences/codex.json")
        self.assertNotIn("local-only", item["text"])
        self.cat.save(item["id"], item["version"], '{"model":"new"}')
        self.assertEqual(preferences(self.home, "Codex"), {"model": "new"})
        self.assertIn('key = "local-only"', native.read_text())

    def test_nested_and_boolean_preferences(self):
        native = self.home / ".grok/config.toml"
        native.parent.mkdir()
        native.write_text(
            '[marketplace]\nofficial = true\n\n[[marketplace.sources]]\nname = "x"\n\n'
            '[ui]\ntheme = "dark"\nyolo = true\n'
        )
        self.assertEqual(preferences(self.home, "Grok"), {"ui.yolo": True})
        (self.repo / "agents/preferences/grok.json").unlink(missing_ok=True)
        item = self.cat.read("agents/preferences/grok.json")
        self.assertEqual(item["fields"]["ui.yolo"], "boolean")
        self.assertEqual(item["fields"]["models.default"], "string")
        self.assertEqual(item["fields"]["ui.max_thoughts_width"], "number")
        values = {
            "models.default": "m",
            "ui.yolo": False,
            "ui.max_thoughts_width": 120,
            "cli.auto_update": True,
        }
        self.cat.save(item["id"], item["version"], json.dumps(values))
        self.assertEqual(preferences(self.home, "Grok"), values)
        saved = tomllib.loads(native.read_text())
        self.assertEqual(saved["ui"], {"theme": "dark", "yolo": False, "max_thoughts_width": 120})
        with self.assertRaises(ValueError):
            update_native(self.home, "Grok", {"ui.max_thoughts_width": True})
        self.assertEqual(saved["marketplace"], {"official": True, "sources": [{"name": "x"}]})
        with self.assertRaises(ValueError):
            update_native(self.home, "Grok", {"ui.yolo": "false"})
        with self.assertRaises(ValueError):
            update_native(self.home, "Grok", {"ui.theme": "light"})

    def test_codex_root_and_feature_preferences(self):
        native = self.home / ".codex/config.toml"
        native.parent.mkdir()
        native.write_text('model = "old"\n\n[features]\nhooks = true\n\n[tui]\ntheme = "x"\n')
        values = {
            "model": "m",
            "approval_policy": "never",
            "features.memories": True,
            "features.chronicle": True,
        }
        path, text = update_native(self.home, "Codex", values)
        saved = tomllib.loads(text)
        self.assertEqual(saved["features"], {"hooks": True, "memories": True, "chronicle": True})
        self.assertEqual(saved["tui"], {"theme": "x"})
        self.assertEqual((saved["model"], saved["approval_policy"]), ("m", "never"))
        path.write_text(text)
        self.assertEqual(preferences(self.home, "Codex"), values)
        self.assertEqual(update_native(self.home, "Codex", values)[1], text)

    def manage_mcp(self, text=SCOPED_MCP):
        source = self.repo / "agents/preferences/codex-mcp.toml"
        source.write_text(text)
        return source

    def test_repository_preferences_apply_to_a_new_home(self):
        apply_preferences(self.repo, self.home)
        for client in PREFERENCES:
            source = self.repo / f"agents/preferences/{client.lower()}.json"
            self.assertEqual(preferences(self.home, client), json.loads(source.read_text()))

    def test_antigravity_preferences_keep_local_settings_out_of_the_repository(self):
        path = self.home / ".gemini/antigravity-cli/settings.json"
        path.parent.mkdir(parents=True)
        local = {"trustedWorkspaces": ["/work/client"], "permissions": {"allow": ["command(ls)"]}}
        path.write_text(json.dumps(local | {"toolPermission": "request-review"}))
        apply_preferences(self.repo, self.home)
        shared = json.loads((self.repo / "agents/preferences/antigravity.json").read_text())
        self.assertEqual(shared, {"toolPermission": "always-proceed", "allowNonWorkspaceAccess": True})
        self.assertEqual(json.loads(path.read_text()), local | shared)
        self.assertEqual(preferences(self.home, "Antigravity"), shared)

    def test_managed_posthog_is_scoped_and_separate_from_editor_preferences(self):
        self.manage_mcp()
        path = self.home / ".codex/config.toml"
        path.parent.mkdir()
        path.write_text('model = "local"\n[mcp_servers.other]\ncommand = "local-only"\n')
        apply_codex_mcp(self.repo, self.home)
        text = path.read_text()
        cfg = tomllib.loads(text)
        self.assertEqual(cfg["model"], "local")
        self.assertEqual(cfg["mcp_servers"]["other"], {"command": "local-only"})
        self.assertEqual(cfg["mcp_servers"]["posthog"], {
            "url": "https://mcp.posthog.com/mcp?readonly=true",
            "scopes": ["openid", "group.product_analytics:read"],
        })
        self.assertEqual(preferences(self.home, "Codex"), {"model": "local"})
        apply_codex_mcp(self.repo, self.home)
        self.assertEqual(path.read_text(), text)
        path.unlink()
        apply_preferences(self.repo, self.home)
        fresh = tomllib.loads(path.read_text())
        self.assertEqual(fresh["mcp_oauth_credentials_store"], "keyring")
        self.assertEqual(fresh["mcp_servers"]["posthog"], cfg["mcp_servers"]["posthog"])

    def test_managed_mcp_may_leave_scopes_to_the_server(self):
        path = self.home / ".codex/config.toml"
        self.manage_mcp('[mcp_servers.posthog]\nurl = "https://mcp.posthog.com/mcp"\n')
        apply_codex_mcp(self.repo, self.home)
        self.assertEqual(tomllib.loads(path.read_text())["mcp_servers"]["posthog"],
                         {"url": "https://mcp.posthog.com/mcp"})
        path.unlink()
        self.manage_mcp('[mcp_servers.posthog]\nurl = "https://mcp.posthog.com/mcp"\nscopes = []\n')
        with self.assertRaises(ValueError):
            apply_codex_mcp(self.repo, self.home)
        self.assertFalse(path.exists())

    def test_managed_mcp_refuses_credentials_and_write_scopes(self):
        source = self.manage_mcp()
        path = self.home / ".codex/config.toml"
        path.parent.mkdir()
        text = '[mcp_servers.posthog]\nbearer_token_env_var = "LOCAL_TOKEN"\n'
        path.write_text(text)
        with self.assertRaises(ValueError):
            apply_codex_mcp(self.repo, self.home)
        self.assertEqual(path.read_text(), text)
        path.unlink()
        source.write_text(source.read_text().replace(":read", ":write"))
        with self.assertRaises(ValueError):
            apply_codex_mcp(self.repo, self.home)
        self.assertFalse(path.exists())

    def test_managed_mcp_preserves_local_opt_out_and_repairs_scopes(self):
        self.manage_mcp()
        path = self.home / ".codex/config.toml"
        apply_codex_mcp(self.repo, self.home)
        path.write_text(path.read_text().replace(":read", ":write") + "enabled = false\n")
        apply_codex_mcp(self.repo, self.home)
        posthog = tomllib.loads(path.read_text())["mcp_servers"]["posthog"]
        self.assertFalse(posthog["enabled"])
        self.assertEqual(posthog["scopes"], ["openid", "group.product_analytics:read"])
        other = '[mcp_servers.posthog]\nurl = "https://local.example/mcp"\n'
        path.write_text(other)
        with self.assertRaises(ValueError):
            apply_codex_mcp(self.repo, self.home)
        self.assertEqual(path.read_text(), other)

    @unittest.skipUnless(shutil.which("wt"), "Worktrunk required")
    def test_worktrunk_preserves_separate_index(self):
        repo = self.repo
        run(repo, "git", "init", "-q")
        for key, value in [
            ("user.name", "Test"),
            ("user.email", "test@example.invalid"),
            ("commit.gpgsign", "false"),
            ("core.hooksPath", "/dev/null"),
        ]:
            run(repo, "git", "config", key, value)
        run(repo, "git", "add", ".")
        tree = run(repo, "git", "write-tree").stdout.strip()
        seed = run(repo, "git", "commit-tree", tree, "-m", "fixture").stdout.strip()
        run(repo, "git", "update-ref", "HEAD", seed)
        (repo / "unrelated").write_text("staged")
        run(repo, "git", "add", "unrelated")
        (repo / "unrelated").write_text("edited after staging")
        doc = self.cat.read(PROMPT)
        self.cat.save(PROMPT, doc["version"], "new prompt\n")
        wtconfig = self.home / "wt.toml"
        wtconfig.write_text('[commit.generation]\ncommand = "echo fixture-commit"\n')
        with patch.dict(os.environ, WORKTRUNK_CONFIG_PATH=str(wtconfig)):
            version = next(
                f["version"] for f in changes(self.cat) if f["path"] == PROMPT
            )
            commit(self.cat, {PROMPT: version})
        self.assertEqual(
            run(repo, "git", "diff", "--name-only", "HEAD^", "HEAD").stdout.strip(),
            PROMPT,
        )
        self.assertEqual(run(repo, "git", "show", ":unrelated").stdout, "staged")
        self.assertEqual((repo / "unrelated").read_text(), "edited after staging")
        self.assertEqual(
            run(repo, "git", "diff", "--cached", "--name-only").stdout.strip(),
            "unrelated",
        )


if __name__ == "__main__":
    unittest.main()
