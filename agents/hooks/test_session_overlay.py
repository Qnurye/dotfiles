import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


HOOK = Path(__file__).with_name("session-overlay.py")
OVERLAY = Path(__file__).resolve().parents[1] / "overlays" / "lody.md"
HARNESSES = ("claude", "codex", "antigravity")
TOP_LEVEL = {"LODY_SESSION_ID": "top"}
SEAT = "cd259584-1a27-4969-9275-fe07b9a07cbb"


def active(overlay, body):
    return (
        "overlay-hook: active\n"
        f"Runtime delegation rules from {overlay}, loaded at session start. "
        f"Apply them above pstack defaults. Do not read the file again.\n\n{body}"
    )


def fallback(overlay):
    return (
        "overlay-hook: fallback\n"
        f"The runtime delegation overlay at {overlay} could not be read. "
        "Say so once and still hold these: panels and isolated or multi-turn writers "
        "run as Lody sessions, never `claude -p` via Bash; wait on delivered results "
        "instead of polling; long non-agent commands use lody_automation run."
    )


def envelope(harness, text):
    if harness == "antigravity":
        return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}
    return {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": text,
        }
    }


def start_event(harness):
    if harness == "antigravity":
        return {"conversationId": "c"}
    return {"session_id": "s", "hook_event_name": "SessionStart", "source": "startup"}


class SessionOverlayHookTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def run_hook(self, harness, stdin, env, hook=HOOK):
        inherited = {k: v for k, v in os.environ.items() if not k.startswith("LODY_")}
        p = subprocess.run(
            [sys.executable, str(hook), harness],
            input=stdin,
            capture_output=True,
            text=True,
            cwd=self.root,
            env={**inherited, "HOME": str(self.root), **env},
        )
        self.assertEqual(p.returncode, 0)
        self.assertEqual(p.stdout.count("\n"), 1)
        return json.loads(p.stdout), p.stderr

    def assert_empty(self, harness, stdin, env):
        self.assertEqual(self.run_hook(harness, stdin, env), ({}, ""))

    def fixture(self, content):
        agents = Path(tempfile.mkdtemp(prefix="path with spaces ", dir=self.root)) / "agents"
        hook = agents / "hooks" / "session-overlay.py"
        hook.parent.mkdir(parents=True)
        shutil.copy(HOOK, hook)
        shutil.copy(HOOK.parents[1] / "newest_model.py", agents)
        overlay = agents / "overlays" / "lody.md"
        if content is not None:
            overlay.parent.mkdir()
            overlay.write_bytes(content)
        return hook, overlay

    def test_top_level_session_injects_full_overlay_for_each_harness(self):
        text = active(OVERLAY, OVERLAY.read_text(encoding="utf-8").strip())
        self.assertLess(len(text), 10_000)
        for harness in HARNESSES:
            for role in ({}, {"LODY_AGENT_ROLE_ID": "role"}):
                with self.subTest(harness=harness, role=bool(role)):
                    self.assertEqual(
                        self.run_hook(
                            harness, json.dumps(start_event(harness)), {**TOP_LEVEL, **role}
                        ),
                        (envelope(harness, text), ""),
                    )

    def offer(self, *models, name="offers.json"):
        path = self.root / ".lody/agent-configs" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"rows": [
            {"key": ["agentConfig", SEAT], "value": {"name": "Codex"}},
            {"key": ["acpCapability", SEAT], "value": {"models": [{"modelId": m} for m in models]}},
        ]}))
        return path

    def test_newest_cells_name_the_highest_offered_version(self):
        body = f"| `astra` | Codex | `{SEAT}` | newest `gpt-*-astra` | x |"
        hook, overlay = self.fixture(body.encode())
        event = json.dumps(start_event("codex"))
        for models, cell in [
            (["gpt-6.9-astra", "gpt-6.10-astra", "gpt-7-sol"], "`gpt-6.10-astra`"),
            (["gpt-7-sol"], "newest `gpt-*-astra`"),
        ]:
            with self.subTest(models=models):
                self.offer(*models)
                self.assertEqual(
                    self.run_hook("codex", event, TOP_LEVEL, hook),
                    (envelope("codex", active(overlay, body.replace("newest `gpt-*-astra`", cell))), ""),
                )

    def test_unreadable_offers_keep_the_newest_instruction(self):
        body = f"| `astra` | Codex | `{SEAT}` | newest `gpt-*-astra` | x |"
        hook, overlay = self.fixture(body.encode())
        for content in ["{", "[]", '{"rows": [{}]}', '{"rows": [{"key": ["acpCapability", "a"], "value": null}]}']:
            with self.subTest(content=content):
                self.offer().write_text(content)
                output, stderr = self.run_hook("codex", json.dumps(start_event("codex")), TOP_LEVEL, hook)
                self.assertEqual(output, envelope("codex", active(overlay, body)))
                self.assertTrue(stderr.startswith("session-overlay: failed to read offered models: "))

    def test_every_overlay_seat_follows_the_newest_model(self):
        seats = [line.split("|") for line in OVERLAY.read_text().splitlines() if line.startswith("| `")]
        for cells in [cells for cells in seats if len(cells) == 7]:
            with self.subTest(seat=cells[1]):
                self.assertNotRegex(cells[1] + cells[4], r"\d")

    def test_lifecycle_sources(self):
        text = active(OVERLAY, OVERLAY.read_text(encoding="utf-8").strip())
        for harness in ("claude", "codex"):
            for change in [
                {"source": "startup"},
                {"source": "clear"},
                {"source": "compact"},
                {"source": None},
                {"hook_event_name": None},
            ]:
                with self.subTest(harness=harness, change=change):
                    event = start_event(harness)
                    event.update(change)
                    event = {k: v for k, v in event.items() if v is not None}
                    self.assertEqual(
                        self.run_hook(harness, json.dumps(event), TOP_LEVEL),
                        (envelope(harness, text), ""),
                    )
            for change in [{"source": "resume"}, {"hook_event_name": "UserPromptSubmit"}]:
                with self.subTest(harness=harness, change=change):
                    self.assert_empty(harness, json.dumps({**start_event(harness), **change}), TOP_LEVEL)
        for event in [{}, {"conversationId": ""}, {"conversationId": "  "}, {"conversationId": None}]:
            with self.subTest(antigravity=event):
                self.assert_empty("antigravity", json.dumps(event), TOP_LEVEL)

    def test_sessions_outside_human_top_level_lody_are_skipped(self):
        for harness in HARNESSES:
            event = json.dumps(start_event(harness))
            for env in [
                {},
                {"LODY_SESSION_ID": "  "},
                {**TOP_LEVEL, "LODY_OPENED_BY_SESSION_ID": "lead"},
                {**TOP_LEVEL, "LODY_PARENT_SESSION_ID": "lead"},
                {**TOP_LEVEL, "LODY_OPENED_BY_SESSION_ID": "lead", "LODY_PARENT_SESSION_ID": "lead"},
                {**TOP_LEVEL, "LODY_AGENT_ROLE_ID": "role", "LODY_OPENED_BY_SESSION_ID": "lead"},
            ]:
                with self.subTest(harness=harness, env=env):
                    self.assert_empty(harness, event, env)

    def test_invalid_input_fails_open(self):
        event = json.dumps(start_event("claude"))
        for harness, stdin in [
            ("claude", ""),
            ("codex", " \n"),
            ("claude", "{"),
            ("codex", "not json"),
            ("antigravity", "[]"),
            ("claude", '"SessionStart"'),
            ("grok", event),
            ("", event),
        ]:
            with self.subTest(harness=harness, stdin=stdin):
                self.assert_empty(harness, stdin, TOP_LEVEL)

    def test_unreadable_overlay_falls_back_to_degraded_rules(self):
        for name, content in [
            ("missing", None),
            ("empty", b""),
            ("blank", b" \n\t\n"),
            ("invalid-utf8", b"profile-version: \xff\xfe\n"),
        ]:
            hook, overlay = self.fixture(content)
            for harness in HARNESSES:
                with self.subTest(name=name, harness=harness):
                    output, stderr = self.run_hook(
                        harness, json.dumps(start_event(harness)), TOP_LEVEL, hook
                    )
                    self.assertEqual(output, envelope(harness, fallback(overlay)))
                    self.assertTrue(stderr.startswith(f"session-overlay: failed to read {overlay}: "))
                    self.assertEqual(stderr.count("\n"), 1)

    def test_runs_from_another_cwd_through_a_path_with_spaces(self):
        body = "# Fixture overlay\n\nprofile-version: fixture\n"
        hook, overlay = self.fixture(body.encode())
        self.assertIn(" ", str(hook))
        self.assertNotEqual(hook.parents[2], self.root)
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                self.assertEqual(
                    self.run_hook(harness, json.dumps(start_event(harness)), TOP_LEVEL, hook),
                    (envelope(harness, active(overlay, body.strip())), ""),
                )


if __name__ == "__main__":
    unittest.main()
