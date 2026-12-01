#!/usr/bin/env python3
"""Three-way merge the upstream pstack mirror into the localized copy."""

import argparse
import difflib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile


REMOTE = "https://github.com/backnotprop/pstack"
ROOTS = ("skills", "docs", "assets", "LICENSE")
BRANCH = "pstack/upstream-sync"
WORKTREE = ".worktrees/pstack-upstream-sync"
CODE = {".ts", ".tsx", ".js", ".mjs", ".cjs", ".py", ".sh"}
DEPENDENCY_KEYS = ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies", "engines")
WORKER_ALLOWED = {"skills/poteto-mode/SKILL.md", "skills/setup-pstack/SKILL.md", "skills/poteto-help/SKILL.md"}

CURSOR_ONLY = re.compile(
    r"~/\.cursor|\.cursor/|\.mdc\b|Cursor Automations|api2\.cursor\.sh|\bupdate_state\b|\bSendToUser\b"
    r"|subagent_type: generalPurpose|cloud_base_branch|\bAskQuestion\b|cursor-agent|environment: \"cloud\"|`/loop`"
)
DIRECT_LAUNCH = re.compile(r"pstack-worker|\bclaude -p\b|\bcodex exec\b|\bagy -p\b")
MODEL_SLUG = re.compile(r"-xhigh-fast\b|-high-fast\b|\binherit-parent\b|pstack-models\.mdc")
INSTALL = re.compile(
    r"\b(?:npx|bunx|pnpm dlx|npm (?:i|install)|pip3? install|brew install|cargo install|go install|uv tool install)\b"
    r"|curl[^|\n]*\|\s*(?:ba|z)?sh"
)
EXECUTABLE = re.compile(
    r"""(?:spawn|spawnSync|execFile|execFileSync)\(\s*["'`]([\w.+-]+)["'`]"""
    r"""|\bfile:\s*["']([\w.+-]+)["']"""
    r"""|binName\(\s*["']([\w.+-]+)["']"""
    r"""|(?:^|[;&|(]\s*|\$\()(?:command -v|which)\s+([\w.+-]+)"""
)
URL = re.compile(r"https?://[^\s\"'`)>\]]+")

BLOCKING = ("conflict", "invariant", "collision")
REVIEW = ("cursor-only", "direct-launch", "model-slug", "install", "dependency", "missing-executable", "new-skill")


@dataclass
class Report:
    base: str
    head: str
    remote: str = REMOTE
    applied: list = field(default_factory=list)
    findings: dict = field(default_factory=dict)

    def add(self, kind, message):
        self.findings.setdefault(kind, []).append(message)

    def outcome(self):
        if any(kind in self.findings for kind in BLOCKING):
            return "blocked"
        if any(kind in self.findings for kind in REVIEW):
            return "review"
        return "clean"

    def render(self):
        lines = [
            f"# pstack upstream {self.base[:8]}..{self.head[:8]}",
            "",
            f"Outcome: {self.outcome()}",
            f"Compare: {self.remote}/compare/{self.base}...{self.head}",
            "",
            f"## Applied ({len(self.applied)})",
            *[f"- {line}" for line in self.applied],
        ]
        for kind in (*BLOCKING, *REVIEW, "network"):
            if kind in self.findings:
                lines += ["", f"## {kind} ({len(self.findings[kind])})", *[f"- {m}" for m in self.findings[kind]]]
        return "\n".join(lines) + "\n"


def run(*args, cwd=None, check=True, data=None):
    result = subprocess.run(args, cwd=cwd, input=data, capture_output=True, check=False)
    if check and result.returncode:
        raise RuntimeError(f"{' '.join(map(str, args))}: {result.stderr.decode(errors='replace').strip()}")
    return result


def git(cwd, *args, check=True):
    return run("git", *args, cwd=cwd, check=check)


def fetch_upstream(cache, remote):
    if not (cache / "HEAD").exists():
        cache.parent.mkdir(parents=True, exist_ok=True)
        run("git", "clone", "--bare", "--quiet", remote, str(cache))
    git(cache, "remote", "set-url", "origin", remote)
    git(cache, "fetch", "--quiet", "--force", "origin", "+HEAD:refs/heads/upstream")
    return git(cache, "rev-parse", "upstream").stdout.decode().strip()


def blob(cache, revision, path):
    result = git(cache, "cat-file", "blob", f"{revision}:{path}", check=False)
    return result.stdout if result.returncode == 0 else None


def changed_paths(cache, base, head):
    output = git(cache, "diff", "--no-renames", "--name-only", base, head, "--", *ROOTS).stdout.decode()
    return [line for line in output.splitlines() if line]


def tree_dirs(cache, revision, root):
    output = git(cache, "ls-tree", "-d", "--name-only", f"{revision}:{root}", check=False).stdout.decode()
    return set(output.splitlines())


def merge_text(ours, base, theirs):
    with tempfile.TemporaryDirectory() as scratch:
        files = []
        for name, content in (("local", ours), ("base", base), ("upstream", theirs)):
            path = Path(scratch) / name
            path.write_bytes(content)
            files.append(str(path))
        result = run("git", "merge-file", "-p", "-L", "local", "-L", "base", "-L", "upstream", *files, check=False)
        if result.returncode < 0 or result.returncode > 127:
            raise RuntimeError(f"git merge-file failed: {result.stderr.decode(errors='replace')}")
        return result.stdout, result.returncode


def is_binary(*contents):
    return any(content is not None and b"\0" in content for content in contents)


def write(path, content):
    if content is None:
        if path.exists():
            path.unlink()
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def merge(cache, base, head, local, report):
    for path in changed_paths(cache, base, head):
        target = local / path
        b, t = blob(cache, base, path), blob(cache, head, path)
        o = target.read_bytes() if target.is_file() else None
        if o == t:
            continue
        if o == b:
            write(target, t)
            report.applied.append(f"{path} ({'deleted' if t is None else 'added' if b is None else 'updated'})")
        elif t is None:
            report.add("conflict", f"{path}: upstream deleted a file that is localized here")
        elif o is None:
            report.add("conflict", f"{path}: upstream changed a file that was removed here")
        elif b is None or is_binary(o, b, t):
            report.add("conflict", f"{path}: local and upstream versions differ and cannot be merged by line")
        else:
            merged, conflicts = merge_text(o, b, t)
            write(target, merged)
            if conflicts:
                report.add("conflict", f"{path}: {conflicts} conflicting hunk(s), markers left in the file")
            else:
                report.applied.append(f"{path} (merged with local edits)")


def added_lines(before, after):
    old = (before or b"").decode(errors="replace").splitlines()
    new = (after or b"").decode(errors="replace").splitlines()
    return [line[1:] for line in difflib.unified_diff(old, new, lineterm="", n=0)
            if line.startswith("+") and not line.startswith("+++")]


def dependency_changes(before, after):
    def load(content):
        try:
            return json.loads(content) if content else {}
        except ValueError:
            return {}
    old, new = load(before), load(after)
    changes = []
    for key in DEPENDENCY_KEYS:
        previous, current = old.get(key, {}), new.get(key, {})
        for name in sorted(set(previous) | set(current)):
            if previous.get(name) != current.get(name):
                changes.append(f"{key}.{name}: {previous.get(name, '-')} -> {current.get(name, '-')}")
    return changes


def is_test(path):
    parts = Path(path).parts
    return "test" in parts or "tests" in parts or ".test." in Path(path).name


def search_path():
    home = Path.home()
    extra = [home / ".local/bin", Path("/etc/profiles/per-user") / home.name / "bin",
             Path("/run/current-system/sw/bin"), Path("/opt/homebrew/bin"), Path("/usr/local/bin")]
    return os.pathsep.join([os.environ.get("PATH", os.defpath), *map(str, extra)])


def scan_delta(cache, base, head, report):
    path_env = search_path()
    missing = {}
    for path in changed_paths(cache, base, head):
        b, t = blob(cache, base, path), blob(cache, head, path)
        if t is None or is_binary(b, t):
            continue
        lines = added_lines(b, t)
        suffix = Path(path).suffix
        for line in lines:
            text = line.strip()
            for kind, pattern in (("cursor-only", CURSOR_ONLY), ("direct-launch", DIRECT_LAUNCH),
                                  ("model-slug", MODEL_SLUG), ("install", INSTALL)):
                if pattern.search(text):
                    report.add(kind, f"{path}: {text[:160]}")
            if suffix in CODE:
                for match in EXECUTABLE.finditer(text):
                    name = next(group for group in match.groups() if group)
                    if not is_test(path) and "." not in name and not shutil.which(name, path=path_env):
                        missing.setdefault(name, set()).add(path)
                for url in URL.findall(text):
                    report.add("network", f"{path}: {url}")
        if Path(path).name == "package.json":
            for change in dependency_changes(b, t):
                report.add("dependency", f"{path}: {change}")
        elif Path(path).name in {"package-lock.json", "bun.lock", "pnpm-lock.yaml", "requirements.txt"} and b is None:
            report.add("dependency", f"{path}: new lockfile")
    for name, paths in sorted(missing.items()):
        report.add("missing-executable", f"{name} is not installed, used by {', '.join(sorted(paths))}")


def check_skills(cache, base, head, repo, local, report):
    shared = set(json.loads((repo / "tools/symlink-guard/links.json").read_text())["skills"])
    for name in sorted(tree_dirs(cache, head, "skills") - tree_dirs(cache, base, "skills")):
        report.add("new-skill", f"skills/{name} will be linked into every client")
        if name in shared:
            report.add("collision", f"skills/{name} collides with agents/skills/{name}")


def check_invariants(local, report):
    contract = local / "skills/poteto-mode/SKILL.md"
    if "\n## Delegation\n" not in contract.read_text():
        report.add("invariant", "poteto-mode lost its Delegation section")
    for path in sorted((local / "skills").rglob("*")):
        if not path.is_file() or "node_modules" in path.parts or path.suffix not in {".md", *CODE}:
            continue
        relative = str(path.relative_to(local))
        text = path.read_text(errors="replace")
        if "<<<<<<< local" in text:
            continue
        if CURSOR_ONLY.search(text):
            report.add("invariant", f"{relative} contains Cursor-only wording")
        if relative not in WORKER_ALLOWED and DIRECT_LAUNCH.search(text):
            report.add("invariant", f"{relative} launches a worker CLI outside the Delegation contract")


def run_tests(worktree, report):
    for test in ("tools/symlink-guard/test_neutrality.py", "tools/symlink-guard/test_guard.py"):
        result = run(sys.executable, "-m", "unittest", test, cwd=worktree, check=False)
        if result.returncode:
            tail = result.stderr.decode(errors="replace").strip().splitlines()[-3:]
            report.add("invariant", f"{test} failed: {' | '.join(tail)}")


def notify(message):
    if sys.platform == "darwin":
        script = f"display notification {json.dumps(message)} with title \"pstack upstream\""
        run("/usr/bin/osascript", "-e", script, check=False)


def prepare_worktree(repo, path):
    if path.exists():
        raise FileExistsError(path)
    git(repo, "worktree", "add", "--quiet", "-B", BRANCH, str(path), "HEAD")


def remove_worktree(repo, path):
    git(repo, "worktree", "remove", "--force", str(path), check=False)
    git(repo, "branch", "-D", BRANCH, check=False)


def primary_checkout(repo):
    common = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.decode().strip()
    return Path(common).parent


def land(repo, worktree, report):
    commit = run("wt", "step", "commit", cwd=worktree, check=False)
    if commit.returncode:
        report.add("invariant", "commit failed: " + commit.stderr.decode(errors="replace").strip()[-300:])
        return False
    merged = git(repo, "merge", "--ff-only", "--quiet", BRANCH, check=False)
    if merged.returncode:
        git(worktree, "rebase", "--quiet", git(repo, "rev-parse", "HEAD").stdout.decode().strip(), check=False)
        merged = git(repo, "merge", "--ff-only", "--quiet", BRANCH, check=False)
    if merged.returncode:
        report.add("invariant", "main could not fast-forward: " + merged.stderr.decode(errors="replace").strip()[-300:])
        return False
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--remote", default=REMOTE)
    parser.add_argument("--cache", type=Path,
                        default=Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "pstack-upstream")
    parser.add_argument("--state", type=Path,
                        default=Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "pstack")
    parser.add_argument("--head", help="merge this upstream revision instead of the remote HEAD")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--check", action="store_true", help="print the pending compare URL and exit")
    modes.add_argument("--dry-run", action="store_true", help="merge in a scratch worktree, report, and discard it")
    parser.add_argument("--notify", action="store_true", help="send a macOS notification with the outcome")
    args = parser.parse_args()

    repo = args.repo.resolve()
    pstack = repo / "agents/pstack"
    base = (pstack / "upstream-rev").read_text().strip()
    head = fetch_upstream(args.cache, args.remote)
    head = git(args.cache, "rev-parse", args.head).stdout.decode().strip() if args.head else head
    if head == base:
        return 0
    if args.check:
        print(f"{args.remote}/compare/{base}...{head}")
        return 0

    primary = primary_checkout(repo)
    worktree = primary / WORKTREE
    if worktree.exists():
        message = f"Pending upstream review in {worktree}. Resolve or remove it before the next sync."
        print(message)
        if args.notify:
            notify(message)
        return 2

    report = Report(base, head, args.remote)
    prepare_worktree(repo, worktree)
    try:
        local = worktree / "agents/pstack"
        merge(args.cache, base, head, local, report)
        (local / "upstream-rev").write_text(head + "\n")
        scan_delta(args.cache, base, head, report)
        check_skills(args.cache, base, head, repo, local, report)
        check_invariants(local, report)
        run_tests(worktree, report)
        outcome = report.outcome()
        landed = outcome == "clean" and not args.dry_run and land(primary, worktree, report)
    except BaseException:
        remove_worktree(primary, worktree)
        raise

    args.state.mkdir(parents=True, exist_ok=True)
    report_path = args.state / f"sync-{head[:12]}.md"
    report_path.write_text(report.render())
    print(report.render(), end="")
    print(f"Report: {report_path}")

    if args.dry_run or landed:
        remove_worktree(primary, worktree)
    if landed:
        message = f"Merged upstream {head[:8]} into main ({len(report.applied)} files)."
        status = 0
    elif args.dry_run:
        message = f"Dry run {report.outcome()} for upstream {head[:8]}."
        status = 0 if report.outcome() == "clean" else 2
    else:
        message = f"Upstream {head[:8]} needs review ({report.outcome()}). Worktree: {worktree}"
        status = 3 if report.outcome() == "blocked" else 2
    print(message)
    if args.notify:
        notify(message)
    return status


if __name__ == "__main__":
    sys.exit(main())
