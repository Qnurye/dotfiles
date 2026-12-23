from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock


TOOL = Path(__file__).resolve().parent / "pr-wait"
URL = "https://github.com/o/r/pull/1"
RUNNING = {"runs": {"IN_PROGRESS": 1}}
PASSED = {"runs": {"SUCCESS": 2}, "suites": ["COMPLETED"]}
REVIEW = {"author": {"login": "bot"}, "state": "APPROVED", "submittedAt": "2026-05-01T00:00:00Z", "url": "u", "commit": {"oid": "abc"}}
GH = """#!{python}
import json, os, pathlib, sys, time
home = pathlib.Path({home!r})
scene = json.loads((home / "scene.json").read_text())
reads = home / "reads"
if sys.argv[1:3] == ["event", "listen"]:
    (home / "listener").write_text(json.dumps([os.getpid(), sys.argv[3:]]))
    if scene.get("disabled"):
        sys.exit("not enabled for this account")
    print(scene.get("status", "Listening for events."), file=sys.stderr, flush=True)
    for after_reads in scene.get("events", []):
        while not reads.exists() or len(reads.read_text()) < after_reads:
            time.sleep(0.02)
        print("{{}}", flush=True)
    time.sleep(float(sys.argv[sys.argv.index("--timeout") + 1]))
    sys.exit(8)
if sys.argv[1:3] == ["pr", "checks"]:
    state = scene["states"][min(len(reads.read_text()), len(scene["states"])) - 1]
    states = [*state.get("runs", {{}}), *state.get("statuses", {{}})]
    print(json.dumps([dict(name="unit", state=name, workflow="ci", link="u") for name in states if name not in state.get("superseded", [])]))
    sys.exit()
with reads.open("a") as log:
    log.write("x")
states = scene["states"]
state = states[min(len(reads.read_text()), len(states)) - 1]
if "error" in state:
    sys.exit(state["error"])
rows = lambda name: [dict(state=key, count=count) for key, count in state.get(name, {{}}).items()]
contexts = dict(checkRunCountsByState=rows("runs"), statusContextCountsByState=rows("statuses"))
commit = dict(
    checkSuites=dict(nodes=[suite if isinstance(suite, dict) else dict(status=suite) for suite in state.get("suites", [])]),
    statusCheckRollup=dict(contexts=contexts) if rows("runs") or rows("statuses") else None,
)
print(json.dumps(dict(data=dict(repository=dict(pullRequest=dict(
    state=state.get("state", "OPEN"), headRefOid=state.get("head", "abc"), author=dict(login="me"),
    reviews=dict(nodes=state.get("reviews", [])), commits=dict(nodes=[dict(commit=commit)]),
))))))
"""


def load():
    loader = SourceFileLoader("pr_wait", str(TOOL))
    module = module_from_spec(spec_from_loader("pr_wait", loader))
    with mock.patch.object(sys, "dont_write_bytecode", True):
        loader.exec_module(module)
    return module


def alive(pid):
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")


class PrWaitTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        gh = self.home / "gh"
        gh.write_text(GH.format(python=sys.executable, home=temporary.name))
        gh.chmod(0o755)
        path = mock.patch.dict(os.environ, {"PATH": f"{temporary.name}:{os.environ['PATH']}"})
        path.start()
        self.addCleanup(path.stop)

    def scene(self, *states, events=(), **options):
        (self.home / "scene.json").write_text(json.dumps({"states": states, "events": events, **options}))

    def listener(self):
        path = self.home / "listener"
        while not path.exists() or not path.read_text():
            time.sleep(0.02)
        return json.loads(path.read_text())

    def assert_no_listener(self):
        pid = self.listener()[0]
        deadline = time.monotonic() + 3
        while alive(pid) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertFalse(alive(pid))

    def wait(self, goal="checks", timeout=20, settle=30, fallback=30, grace=30, safety=30, **options):
        module = load()
        module.SETTLE_SECONDS, module.FALLBACK_SECONDS = settle, fallback
        module.START_GRACE_SECONDS, module.SAFETY_SECONDS = grace, safety
        with mock.patch("sys.stderr"):
            status, report = module.wait(URL, goal, timeout=timeout, **options)
        self.assert_no_listener()
        return status, report["result"], report["source"]

    def test_each_event_leads_to_one_read_until_the_checks_settle(self):
        self.scene(RUNNING, RUNNING, PASSED, events=[1, 2])
        self.assertEqual(self.wait(), (0, "passed", "events"))
        self.assertEqual((self.home / "reads").read_text(), "xxx")
        arguments = " ".join(self.listener()[1])
        self.assertIn("com.github.pull_request.check_suite.status.changed.v1", arguments)
        self.assertIn(f"--resource {URL} ", arguments)

    def test_failed_checks(self):
        self.scene(RUNNING, {"runs": {"FAILURE": 1, "SUCCESS": 1}}, events=[1])
        self.assertEqual(self.wait(), (1, "failed", "events"))

    def test_state_that_lags_behind_its_event_is_read_again(self):
        self.scene(RUNNING, RUNNING, PASSED, events=[1])
        self.assertEqual(self.wait(settle=0.2), (0, "passed", "events"))

    def test_lost_event_is_found_by_the_safety_read(self):
        self.scene(RUNNING, RUNNING, RUNNING, PASSED)
        self.assertEqual(self.wait(settle=0.1, safety=0.1), (0, "passed", "events"))
        (self.home / "reads").unlink()
        self.assertEqual(self.wait(settle=0.1, timeout=1), (8, "timeout", "events"))

    def test_account_without_event_streams_falls_back_to_reading(self):
        self.scene(RUNNING, RUNNING, PASSED, disabled=True)
        self.assertEqual(self.wait(fallback=0.2), (0, "passed", "polling"))

    def test_open_actions_suite_and_commit_status_keep_it_waiting(self):
        self.scene({**PASSED, "suites": ["QUEUED"]}, {**PASSED, "suites": ["COMPLETED"]}, events=[1])
        self.assertEqual(self.wait(), (0, "passed", "events"))
        self.assertEqual((self.home / "reads").read_text(), "xx")
        (self.home / "reads").unlink()
        self.scene({**PASSED, "statuses": {"PENDING": 1}}, {**PASSED, "statuses": {"PENDING": 1}}, {**PASSED, "statuses": {"ERROR": 1}})
        self.assertEqual(self.wait(settle=0.1, safety=0.1), (1, "failed", "events"))

    def test_checks_of_another_head_do_not_count(self):
        self.scene({**PASSED, "head": "old"}, {**PASSED, "head": "new"}, events=[1])
        self.assertEqual(self.wait(head="new"), (0, "passed", "events"))
        (self.home / "reads").unlink()
        self.scene({**PASSED, "head": "old"})
        self.assertEqual(self.wait(head="new", grace=0.2), (4, "other_head", "events"))

    def test_pull_request_without_checks_ends_after_the_grace_period(self):
        self.scene({})
        self.assertEqual(self.wait(grace=0.2), (4, "no_checks", "events"))

    def test_closed_and_merged(self):
        self.scene(RUNNING, {**RUNNING, "state": "CLOSED"}, events=[1])
        self.assertEqual(self.wait(), (3, "closed", "events"))
        (self.home / "reads").unlink()
        self.scene({}, {"state": "MERGED"}, events=[1])
        self.assertEqual(self.wait("merge"), (0, "merged", "events"))
        self.scene({**PASSED, "state": "MERGED"})
        self.assertEqual(self.wait(), (0, "passed", "events"))

    def test_only_a_submitted_review_of_the_head_by_someone_else_counts(self):
        others = [
            {**REVIEW, "commit": {"oid": "old"}},
            {**REVIEW, "author": {"login": "me"}},
            {**REVIEW, "submittedAt": None},
        ]
        self.scene({"reviews": others}, {"reviews": [*others, REVIEW]}, events=[1])
        self.assertEqual(self.wait("review"), (0, "reviewed", "events"))
        self.assertEqual((self.home / "reads").read_text(), "xx")
        self.assertEqual(self.wait("review", timeout=0.6, after=REVIEW["submittedAt"]), (8, "timeout", "events"))

    def test_failed_read_is_retried(self):
        self.scene({"error": "HTTP 502"}, PASSED)
        self.assertEqual(self.wait(fallback=0.2), (0, "passed", "events"))

    def test_a_pull_request_that_was_never_readable_ends_the_wait(self):
        self.scene({"error": "error connecting to api.github.com"})
        with self.assertRaisesRegex(ConnectionError, "error connecting"):
            self.wait(fallback=0.1, grace=0.4)
        self.assert_no_listener()

    def test_superseded_failure_does_not_count(self):
        self.scene({"runs": {"SUCCESS": 1, "CANCELLED": 1}, "superseded": ["CANCELLED"], "suites": ["COMPLETED"]})
        self.assertEqual(self.wait(), (0, "passed", "events"))

    def test_workflows_that_need_approval_are_not_a_pass(self):
        suite = {"status": "COMPLETED", "conclusion": "ACTION_REQUIRED", "workflowRun": {"event": "pull_request", "workflow": {"name": "ci"}}}
        self.scene({**PASSED, "suites": [suite]})
        self.assertEqual(self.wait(), (4, "approval_required", "events"))

    def test_new_head_gets_its_own_grace_period(self):
        self.scene({**RUNNING, "head": "old"}, {**RUNNING, "head": "old"}, {"head": "new"}, {**PASSED, "head": "new"}, events=[2, 3])
        self.assertEqual(self.wait(settle=0.6, grace=0.5), (0, "passed", "events"))

    def test_detached_stream_keeps_the_fallback_reads(self):
        self.scene(*[RUNNING] * 6, PASSED, status="Could not create the subscription, retrying: HTTP 503")
        self.assertEqual(self.wait(fallback=0.2, timeout=5), (0, "passed", "events"))
        self.assertEqual((self.home / "reads").read_text(), "xxxxxxx")

    def test_check_that_passes_before_actions_start_is_not_the_end(self):
        self.scene({"runs": {"SUCCESS": 1}}, {**PASSED, "suites": ["QUEUED"]}, PASSED, events=[2])
        self.assertEqual(self.wait(settle=0.3), (0, "passed", "events"))
        self.assertEqual((self.home / "reads").read_text(), "xxx")
        (self.home / "reads").unlink()
        self.scene({"runs": {"SUCCESS": 1}})
        self.assertEqual(self.wait(settle=0.3), (0, "passed", "events"))

    def run_tool(self, *arguments):
        return subprocess.Popen(
            [sys.executable, TOOL, *arguments], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )

    def test_command_line_reports_errors_apart_from_failed_checks(self):
        self.scene(PASSED)
        process = self.run_tool("checks", f"{URL}/files")
        output, _ = process.communicate()
        self.assertEqual((process.returncode, json.loads(output)["url"]), (0, URL))
        self.scene({"error": "GraphQL: Could not resolve to a PullRequest with the number of 1."})
        for arguments, message in ((["checks", URL], "Could not resolve"), (["checks", "o/r#1"], "Not a github.com pull request")):
            with self.subTest(arguments=arguments):
                process = self.run_tool(*arguments)
                self.assertIn(message, process.communicate()[1])
                self.assertEqual(process.returncode, 70)

    def test_a_stopped_wait_leaves_no_listener(self):
        self.scene(RUNNING)
        for number in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=number):
                (self.home / "listener").unlink(missing_ok=True)
                process = self.run_tool("checks", URL)
                self.listener()
                process.send_signal(number)
                process.communicate()
                self.assertEqual(process.returncode, 128 + number)
                self.assert_no_listener()


if __name__ == "__main__":
    unittest.main()
