"""Keep the middle dot (U+00B7) out of files and messages that agents produce."""

import contextlib
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

DOT = "\u00b7"
ENTITY = r"&(?:middot|centerdot|CenterDot);|&#0*183;|&#[xX]0*[bB]7;"
ESCAPE = r"\\u00[bB]7|\\u\{0*[bB]7\}|\\x[bB]7|\\0{1,4}[bB]7(?![0-9a-fA-F])"
LITERAL = re.compile(DOT)
RENDERED = re.compile(f"{DOT}|{ENTITY}|{ESCAPE}")

PACKAGED = {
    ".docx": r"word/(?:document|header\d*|footer\d*|footnotes|endnotes|comments)\.xml",
    ".pptx": r"ppt/(?:slides|notesSlides)/[^/]+\.xml",
    ".xlsx": r"xl/(?:sharedStrings|workbook|worksheets/[^/]+)\.xml",
    ".odt": r"content\.xml",
    ".odp": r"content\.xml",
    ".ods": r"content\.xml",
    ".epub": r".+\.x?html?",
}
PARAGRAPH_END = re.compile(r"</(?:w:p|a:p|si|c|text:p|text:h|p|h\d|li|td|title)>")
DOCUMENTS = {
    *(".html", ".htm", ".xhtml", ".md", ".mdx", ".markdown", ".svg"),
    *(".rst", ".adoc", ".tex", ".typ", ".rtf", ".pdf", ".ipynb"),
    *PACKAGED,
}
WEB_SOURCES = {
    *(".css", ".scss", ".less", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"),
    *(".vue", ".svelte", ".astro", ".json", ".jsonl", ".yaml", ".yml", ".xml"),
}
FOREIGN_DIRECTORIES = {
    *(".git", "node_modules", "vendor", "third_party", ".venv", ".system_generated"),
}
TEST_FILE = re.compile(
    r"(?:^|/)(?:tests?|__tests__|__snapshots__|fixtures)/"
    r"|[._-](?:test|spec)\.\w+$|(?:^|/)test_[^/]+$"
)

WRITE_TOOLS = {
    *("Edit", "Write", "MultiEdit", "NotebookEdit", "apply_patch"),
    *("write_file", "edit_file"),
    *("write", "search_replace", "hashline_edit", "StrReplace", "EditNotebook"),
}
SHELL_TOOLS = {"Bash", "Shell", "run_terminal_command", "run_command", "run_workflow"}
PATH_KEYS = ("file_path", "notebook_path", "path", "target_notebook", "Path")
PATCH_TARGET = re.compile(
    r"^\*\*\* (?:(?:Add|Update) File|Move to): (.+)$", re.MULTILINE
)
FILE_PUBLISHERS = re.compile(r"^(?:Artifact|SendUserFile)$|lody_upload$")
REMOTE_WRITE = re.compile(
    r"(?:docs|gmail|calendar|drive|notion|slack|linear|github|figma)[\w-]*?_+"
    r"(?:create|update|batch|send|reply|respond|forward|post|append|write|edit|insert|add|publish|comment)\w*$"
    r"|lody_today_edit$",
    re.IGNORECASE,
)
SELECTOR_KEYS = {
    *("target", "anchor", "find", "query", "expectText"),
    *("old", "old_string", "old_str", "old_text", "oldText", "oldString"),
}
FILE_REFERENCE = re.compile(r"sha256:[0-9a-f]{64}:(/.+)")

SEARCH_CALL = re.compile(r"\b(?:rg|grep)\b(?:'[^']*'|\"[^\"]*\"|[^\n;|&'\"])*")
IMPORTS_CONTENT = re.compile(
    r"\b(?:curl|wget|aria2c|yt-dlp|tar|unzip|ditto|rsync"
    r"|(?:npm|pnpm|yarn|bun|pip|uv|brew|nix)\s+(?:i|install|add|ci|sync|create|dlx)"
    r"|wt\s+switch"
    r"|git\s+(?:-C\s+\S+\s+)?(?:clone|pull|checkout|switch|merge|rebase|stash|restore|reset|cherry-pick|apply|worktree)"
    r"|gh\s+(?:api|repo|run|release\s+download|pr\s+(?:checkout|diff|view)|issue\s+view))\b"
)
GITHUB_POST = re.compile(
    r"\bgh\s+(?:pr|issue|release|gist)\s+(?:create|edit|comment|review)\b"
)
UPLOAD = re.compile(
    r"\bgh\s+(?:pr|issue|release|gist)\s+(?:create|edit|comment|review|upload)\b"
    r"|\b(?:aws\s+s3|rclone|scp|wrangler|vercel|netlify)\b"
)

SIZE_LIMIT = 20_000_000
MINIFIED_LINE = 5_000
MAX_STOP_BLOCKS = 3
SHOWN_LINES = 12
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
RULE = "用户规定产物中不使用间隔号（U+00B7）"
REWRITE = (
    "按语义改成标点、换行或独立元素，不要换成 HTML 实体、转义或其他形近圆点。"
    "只有检测该字符的代码例外，用码点 183 构造它。"
)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def pattern_for(path):
    if path.suffix.lower() in DOCUMENTS | WEB_SOURCES:
        return RENDERED
    return LITERAL


def is_exempt(path):
    if FOREIGN_DIRECTORIES & set(path.parts):
        return True
    return path.suffix.lower() not in DOCUMENTS and bool(TEST_FILE.search(str(path)))


def packaged_lines(path):
    with zipfile.ZipFile(path) as package:
        for member in package.namelist():
            if not re.fullmatch(PACKAGED[path.suffix.lower()], member):
                continue
            xml = package.read(member).decode("utf-8", "ignore")
            for paragraph in PARAGRAPH_END.split(xml):
                bullet = re.search(r'buChar char="([^"]*)"', paragraph)
                text = re.sub(r"<[^>]*>", "", paragraph)
                yield member, (bullet[1] if bullet else "") + text


def text_lines(path):
    suffix = path.suffix.lower()
    if suffix in PACKAGED:
        yield from packaged_lines(path)
        return
    if suffix == ".pdf":
        raw = subprocess.run(
            ["pdftotext", str(path), "-"],
            capture_output=True,
            check=False,
            timeout=10,
        ).stdout
    else:
        raw = path.read_bytes()
        if b"\0" in raw[:8192]:
            return
    yield from enumerate(raw.decode("utf-8", "ignore").splitlines(), 1)


def dotted_lines(path):
    if is_exempt(path):
        return []
    pattern = pattern_for(path)
    try:
        if not path.is_file() or path.stat().st_size > SIZE_LIMIT:
            return []
        return [
            (where, line.strip())
            for where, line in text_lines(path)
            if len(line) <= MINIFIED_LINE and pattern.search(line)
        ]
    except (OSError, zipfile.BadZipFile, subprocess.SubprocessError):
        return []


def excerpt(text):
    at = RENDERED.search(text).start()
    return " ".join(text[max(0, at - 24) : at + 24].split())


def report(found):
    shown = [f"- {where}  {excerpt(text)}" for where, text in found[:SHOWN_LINES]]
    if len(found) > SHOWN_LINES:
        shown.append(f"- 另有 {len(found) - SHOWN_LINES} 处")
    return "\n".join(shown)


def git(directory, *args):
    try:
        result = subprocess.run(
            ["git", "-C", str(directory), *args],
            capture_output=True,
            check=False,
            timeout=5,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.decode("utf-8", "ignore") if result.returncode == 0 else ""


def repository_of(directory):
    for candidate in (directory, *directory.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def committed_lines(path, revision="HEAD"):
    source = git(path.parent, "show", f"{revision}:./{path.name}")
    pattern = pattern_for(path)
    return [line.strip() for line in source.splitlines() if pattern.search(line)]


def changed_at(path):
    try:
        return path.stat().st_ctime
    except OSError:
        return 0


class ShellCommand:
    def __init__(self, text, cwd, started):
        self.text = text
        self.started = started
        self.commits = "commit" in text
        assigned = dict(re.findall(r"\b(\w+)=['\"]?([^\s'\";&|()]+)", text))
        expanded = re.sub(r"\$\{?(\w+)\}?", lambda m: assigned.get(m[1], m[0]), text)
        words = set(re.findall(r"[^\s'\"`;|&<>()=,{}\[\]$*?]+", expanded)[:4000])
        for quoted in re.findall(r"'([^'\n]{1,400})'|\"([^\"\n]{1,400})\"", expanded):
            words.update(quoted)
        self.words = {os.path.expanduser(w) for w in words if re.search(r"[./~]", w)}
        self.directories = [cwd]
        for word in sorted(self.words):
            path = self.resolve(cwd, word)
            if path and path.is_dir() and path not in self.directories:
                self.directories.append(path)
        self.directories = self.directories[:12]

    @staticmethod
    def resolve(base, word):
        try:
            path = Path(os.path.realpath(base / word))
            path.exists()
            return path
        except (OSError, ValueError):
            return None

    def named_files(self):
        files = set()
        for word in self.words:
            for base in self.directories[:1] if word[0] == "/" else self.directories:
                path = self.resolve(base, word)
                if path and path.is_file():
                    files.add(path)
        return files

    def revision_before(self, directory):
        if not self.commits:
            return "HEAD"
        age = f"--min-age={int(self.started) - 1}"
        return git(directory, "rev-list", "-1", age, "HEAD").strip() or EMPTY_TREE

    def neighbouring_files(self):
        repositories = {repository_of(d) for d in self.directories} - {None}
        for root in repositories - {Path.home()}:
            status = git(
                root,
                *("status", "--porcelain", "-z", "--no-renames"),
                "--untracked-files=all",
            )
            names = [entry[3:] for entry in status.split("\0")]
            if self.commits:
                before = self.revision_before(root)
                names += git(root, "diff", "--name-only", "-z", before).split("\0")
            yield from (root / name for name in names if name)
        shared = {Path.home(), Path("/"), Path("/private/tmp"), Path("/tmp")}
        shared.add(Path(tempfile.gettempdir()).resolve())
        for directory in self.directories:
            if directory in shared or repository_of(directory):
                continue
            with contextlib.suppress(OSError), os.scandir(directory) as entries:
                yield from (directory / e.name for e in entries if e.is_file())

    def wrote(self, line):
        text = SEARCH_CALL.sub("", self.text)
        return any(
            line[max(0, m.start() - 1) : m.end() + 1] in text
            for m in RENDERED.finditer(line)
        )

    def is_product(self, path):
        return path.suffix.lower() in DOCUMENTS and not IMPORTS_CONTENT.search(
            self.text
        )


class Session:
    def __init__(self, session_id):
        self.cache = Path(tempfile.gettempdir()) / f"dotfiles-middot-hook-{os.getuid()}"
        self.cache.mkdir(mode=0o700, exist_ok=True)
        info = self.cache.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700
        ):
            raise PermissionError(f"unsafe hook cache: {self.cache}")
        self.file = self.cache / (digest(session_id) + ".json")
        self.files = {}
        self.calls = {}
        self.notices = {}
        self.blocks = {"turn": "", "count": 0}

    def __enter__(self):
        self.lock = self.file.with_suffix(".lock").open("w")
        fcntl.flock(self.lock, fcntl.LOCK_EX)
        with contextlib.suppress(OSError, ValueError):
            vars(self).update(json.loads(self.file.read_text()))
        return self

    def __exit__(self, *_):
        saved = {k: getattr(self, k) for k in ("files", "calls", "notices", "blocks")}
        fresh = self.file.with_suffix(".new")
        fresh.write_text(json.dumps(saved))
        fresh.replace(self.file)
        self.lock.close()

    def entry(self, path):
        blank = {"known": [], "pending": False, "owner": "", "written": 0}
        return self.files.setdefault(str(path), blank)

    def is_pending(self, path):
        return self.files.get(str(path), {}).get("pending", False)

    def known(self, path):
        return self.files.get(str(path), {}).get("known", [])

    def allow(self, path, hashes):
        merged = {*self.known(path), *hashes}
        if merged:
            self.entry(path)["known"] = sorted(merged)

    def remember(self, path):
        if self.is_pending(path):
            return
        running = [c["started"] for c in self.calls.values() if not c["lasting"]]
        if running and changed_at(path) >= min(running):
            lines = committed_lines(path)
        else:
            lines = [line for _, line in dotted_lines(path)]
        self.allow(path, map(digest, lines))

    def unknown_lines(self, path):
        known = set(self.known(path))
        return [
            (where, line)
            for where, line in dotted_lines(path)
            if digest(line) not in known
        ]

    def flag(self, path, owner):
        lines = self.unknown_lines(path)
        entry = self.entry(path)
        entry.update(pending=bool(lines), owner=owner)
        return [(f"{path}:{where}", line) for where, line in lines]

    def pending(self, owner):
        found = []
        for name, entry in list(self.files.items()):
            if entry["pending"] and owner in ("", entry["owner"]):
                found += self.flag(Path(name), entry["owner"])
        return found

    def release(self, owner):
        for name, entry in self.files.items():
            if entry["pending"] and owner in ("", entry["owner"]):
                lines = [line for _, line in dotted_lines(Path(name))]
                self.allow(name, map(digest, lines))
                entry["pending"] = False

    def claimed_elsewhere(self, path, since):
        for other in self.cache.glob("*.json"):
            with contextlib.suppress(OSError, ValueError, KeyError):
                if other == self.file or other.stat().st_mtime < since:
                    continue
                files = json.loads(other.read_text())["files"]
                if str(path) in files and files[str(path)]["written"] >= since:
                    return True
        return False

    def inherit(self, path, call):
        for source in call["sources"]:
            self.allow(path, self.known(source))

    def settle(self, call, sweep=True):
        found = []
        for path in map(Path, call["paths"]):
            if str(path) not in self.files:
                self.inherit(path, call)
            found += self.flag(path, call["owner"])
            self.entry(path)["written"] = time.time()
        if call["command"]:
            command = ShellCommand(call["command"], Path(call["cwd"]), call["started"])
            named = command.named_files()
            swept = set(command.neighbouring_files()) if sweep else set()
            for path in sorted(named | swept):
                if changed_at(path) < call["started"]:
                    continue
                if path in named or not self.claimed_elsewhere(path, call["started"]):
                    found += self.settle_shell_file(path, command, call)
        return found

    def settle_shell_file(self, path, command, call):
        if not self.unknown_lines(path):
            return []
        if str(path) not in self.files:
            before = command.revision_before(path.parent)
            self.allow(path, map(digest, committed_lines(path, before)))
            self.inherit(path, call)
        if not self.is_pending(path) and not command.is_product(path):
            lines = [line for _, line in self.unknown_lines(path)]
            foreign = [line for line in lines if not command.wrote(line)]
            self.allow(path, map(digest, foreign))
        return self.flag(path, call["owner"])


def outgoing_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from outgoing_strings(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            if key not in SELECTOR_KEYS:
                yield from outgoing_strings(item)


class Event:
    def __init__(self, raw):
        self.raw = raw
        self.antigravity = "conversationId" in raw
        self.cwd = Path(os.path.realpath(raw.get("cwd") or os.getcwd()))
        if self.antigravity:
            call = raw.get("toolCall") or {}
            self.tool, self.input = call.get("name", ""), call.get("args") or {}
            own = raw["conversationId"]
            self.session = raw.get("rootConversationId") or own
            self.owner = "" if own == self.session else own
            call_id = call.get("id")
        else:
            self.tool = raw.get("tool_name") or raw.get("toolName") or ""
            self.input = raw.get("tool_input") or raw.get("toolInput") or {}
            self.session = raw.get("session_id") or raw.get("sessionId")
            self.owner = raw.get("agent_id") or ""
            call_id = raw.get("tool_use_id") or raw.get("toolUseId")
        if self.tool == "call_mcp_tool":
            self.tool = f"{self.input['ServerName']}__{self.input['ToolName']}"
            self.input = self.input.get("Arguments") or {}
        elif set(self.input) == {"tool_name", "tool_input"}:
            self.input = self.input["tool_input"]
        self.call_id = call_id or digest(json.dumps([self.tool, self.input]))

    def resolve(self, name):
        return Path(os.path.realpath(self.cwd / name.removeprefix("file://")))

    def written_paths(self):
        if self.tool not in WRITE_TOOLS:
            return []
        if self.tool == "apply_patch":
            names = PATCH_TARGET.findall(self.input["command"])
        else:
            names = [self.input[key] for key in PATH_KEYS if self.input.get(key)][:1]
        return [self.resolve(name) for name in names]

    def command(self):
        if self.tool not in SHELL_TOOLS:
            return ""
        if self.tool == "run_workflow":
            return " ".join(outgoing_strings(self.input))
        return self.input.get("command") or self.input.get("CommandLine") or ""

    def keeps_running(self):
        response = self.raw.get("tool_response")
        return bool(
            self.input.get("run_in_background")
            or (isinstance(response, dict) and response.get("backgroundTaskId"))
        )

    def work_in_progress(self):
        return bool(
            self.raw.get("background_tasks")
            or self.raw.get("backgroundTasks")
            or self.raw.get("fullyIdle") is False
        )

    def turn_ended_normally(self):
        if self.antigravity:
            return self.raw.get("terminationReason") == "NO_TOOL_CALL"
        return self.raw.get("reason", "end_turn") == "end_turn"

    def starts_new_turn(self, previous):
        continuing = (
            self.raw.get("stop_hook_active")
            or self.raw.get("stopHookActive")
            or self.raw.get("executionNum")
        )
        return not continuing and self.turn() != previous

    def turn(self):
        keys = ("prompt_id", "promptId", "turn_id")
        turn = next((self.raw[k] for k in keys if self.raw.get(k)), "")
        return f"{self.owner}:{turn}"


def outbound_violations(event, session):
    found = []
    command = event.command()
    if command:
        text = SEARCH_CALL.sub("", command)
        if GITHUB_POST.search(text) and RENDERED.search(text):
            found.append(("命令", text))
        if UPLOAD.search(text):
            named = ShellCommand(command, event.cwd, 0).named_files()
            for path in sorted(filter(session.is_pending, named)):
                found += session.flag(path, event.owner)
        return found
    publishes_files = bool(FILE_PUBLISHERS.search(event.tool))
    if not publishes_files and not REMOTE_WRITE.search(event.tool):
        return []
    for text in outgoing_strings(event.input):
        reference = FILE_REFERENCE.fullmatch(text)
        name = reference[1] if reference else text if publishes_files else ""
        path = event.resolve(name) if name and "\0" not in name else None
        if path and os.path.isfile(path):
            if event.tool == "Artifact" or session.is_pending(path):
                found += session.flag(path, event.owner)
        elif RENDERED.search(text):
            found.append(("参数", text))
    return found


def before_tool(event, session):
    found = outbound_violations(event, session)
    if found:
        reason = (
            f"{RULE}，本次调用没有执行，以下内容仍含有它：\n{report(found)}\n{REWRITE}"
        )
        if event.antigravity:
            return {"decision": "deny", "reason": reason}
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }
    paths, command = event.written_paths(), event.command()
    if paths or command:
        started = time.time()
        sources = ShellCommand(command, event.cwd, started).named_files()
        for path in [*paths, *sources]:
            session.remember(path)
        session.calls[event.call_id] = {
            "started": started,
            "cwd": str(event.cwd),
            "command": command,
            "paths": [str(path) for path in paths],
            "sources": [str(path) for path in [*paths, *sources]],
            "owner": event.owner,
            "lasting": False,
        }
    return {}


def after_tool(event, session):
    call = session.calls.get(event.call_id)
    if not call:
        return {}
    found = session.settle(call)
    if not event.keeps_running():
        del session.calls[event.call_id]
    if not found:
        return {}
    notice = f"{RULE}，以下位置仍含有它：\n{report(found)}\n{REWRITE}"
    if event.antigravity:
        session.notices[event.raw["conversationId"]] = notice
        return {}
    return {
        "hookSpecificOutput": {
            "hookEventName": event.raw.get("hook_event_name") or "PostToolUse",
            "additionalContext": notice,
        }
    }


def before_model(event, session):
    notice = session.notices.pop(event.raw["conversationId"], None)
    if not notice:
        return {}
    return {"injectSteps": [{"systemMessage": {"systemMessage": notice}}]}


def before_stop(event, session):
    if not event.turn_ended_normally():
        return {}
    in_progress = event.work_in_progress()
    for call_id, call in list(session.calls.items()):
        if call["owner"] != event.owner and (event.owner or in_progress):
            continue
        session.settle(call, sweep=not call["lasting"])
        if in_progress:
            call["lasting"] = True
        else:
            del session.calls[call_id]
    found = session.pending(event.owner)
    if not found or event.starts_new_turn(session.blocks["turn"]):
        session.blocks = {"turn": event.turn(), "count": 0}
    if not found:
        return {}
    if session.blocks["count"] >= MAX_STOP_BLOCKS:
        session.blocks["count"] = 0
        session.release(event.owner)
        if event.antigravity:
            return {}
        return {
            "systemMessage": f"已拦截 {MAX_STOP_BLOCKS} 次，以下位置仍含间隔号（U+00B7），不再拦截：\n{report(found)}"
        }
    session.blocks["count"] += 1
    session.notices.pop(event.raw.get("conversationId"), None)
    return {
        "decision": "continue" if event.antigravity else "block",
        "reason": f"{RULE}，结束前先处理以下位置：\n{report(found)}\n{REWRITE}",
    }


PHASES = {
    "pre": before_tool,
    "post": after_tool,
    "notify": before_model,
    "stop": before_stop,
}


def main():
    phase, raw = sys.argv[1], {}
    try:
        raw = json.load(sys.stdin)
        event = Event(raw)
        with Session(event.session) as session:
            output = PHASES[phase](event, session)
    except Exception as error:
        print(f"ban-middot {phase}: {error!r}", file=sys.stderr)
        output = {"systemMessage": f"间隔号检查没有运行（{phase}）：{error!r}"}
        if "conversationId" in raw:
            output = {}
    if not output and phase == "pre" and "conversationId" in raw:
        output = {"decision": "allow"}
    print(json.dumps(output, ensure_ascii=False))


if __name__ == "__main__":
    main()
