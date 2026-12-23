import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
LISTINGS = {
    "claude": "",
    "codex": json.dumps({"models": [
        {"slug": "gpt-8-astra", "visibility": "hide"},
        {"slug": "gpt-6.9-astra", "visibility": "list"},
        {"slug": "gpt-6.10-astra", "visibility": "list"},
        {"slug": "gpt-7-sol", "visibility": "list"},
    ]}),
    "agy": "gemini-4-neon-high\tNeon\ngemini-4-neon-xhigh\tNeon\ngemini-5-neon-xhigh\tNeon\n"
           "gemini-pro-orchestrator-neon\tOrchestrator\n",
    "grok": "Default model: grok-4.7\n\n  * grok-4.7 (default)\n  * grok-4.7-build-fast\n  * grok-4.6\n",
}
STUB = """#!{python}
import json, sys
if sys.argv[1:] in (["models"], ["debug", "models"]):
    print({listing!r})
else:
    print(json.dumps([sys.argv[1:], sys.stdin.read()]))
"""


class WorkerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        (self.home / ".agents").mkdir()
        (self.home / ".agents/pstack-models.md").symlink_to(HERE / "models.md")
        self.bin = self.home / ".local/bin"
        self.bin.mkdir(parents=True)
        (self.bin / "pstack-worker").symlink_to(HERE / "worker")
        self.brief = self.home / "brief.md"
        self.brief.write_text("newest:gpt-*-astra is text")
        for name, listing in LISTINGS.items():
            self.stub(name, listing)

    def stub(self, name, listing):
        path = self.bin / name
        path.write_text(STUB.format(python=sys.executable, listing=listing))
        path.chmod(0o755)

    def launch(self, seat):
        environment = {**os.environ, "HOME": str(self.home), "PATH": str(self.bin)}
        return subprocess.run(
            [sys.executable, self.bin / "pstack-worker", "arena runners", self.brief, "--seat", seat],
            capture_output=True, text=True, env=environment)

    def test_each_seat_runs_the_newest_model_of_its_family(self):
        for seat, flag, model in [
            ("opus", "--model", "opus"),
            ("astra", "--model", "gpt-6.10-astra"),
            ("neon", "--model", "gemini-5-neon-xhigh"),
            ("grok", "-m", "grok-4.7"),
        ]:
            with self.subTest(seat=seat):
                result = self.launch(seat)
                self.assertEqual(result.returncode, 0, result.stderr)
                arguments, stdin = json.loads(result.stdout)
                self.assertEqual(arguments[arguments.index(flag) + 1], model)
                self.assertIn(self.brief.read_text(), [stdin, *arguments])

    def test_a_family_without_models_is_reported(self):
        self.stub("codex", json.dumps({"models": []}))
        result = self.launch("astra")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("offers no model matching gpt-*-astra", result.stderr)

    def test_seats_carry_no_model_version(self):
        config = json.loads((HERE / "models.md").read_text().split("```json\n", 1)[1].split("\n```", 1)[0])
        seats = {seat for role in config["roles"].values() for seat in role}
        self.assertEqual(seats, set(config["commands"]))
        for command in [seats, *config["commands"].values()]:
            for argument in command:
                self.assertNotRegex(argument, r"\d")


if __name__ == "__main__":
    unittest.main()
