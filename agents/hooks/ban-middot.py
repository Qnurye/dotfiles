"""Keep the middle dot (U+00B7) out of files and messages that agents produce."""

import contextlib
import fcntl
import functools
import glob
import hashlib
import itertools
import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from collections import Counter, namedtuple
from pathlib import Path

DOT = "\u00b7"
ENTITY = (
    r"&middot;?|&(?:centerdot|CenterDot);"
    r"|&#0*183(?!\d);?|&#[xX]0*[bB]7(?![0-9a-fA-F]);?"
)
ESCAPE = (
    r"\\u00[bB]7|\\u\{0*[bB]7\}|\\x[bB]7|\\u183\b"
    r"|\\0{1,4}[bB]7(?![0-9a-fA-F])|(?<=[\"'\s])\\[bB]7(?=[\"'\s])"
)
LITERAL = re.compile(DOT)
RENDERED = re.compile(f"{DOT}|{ENTITY}|{ESCAPE}")
MARKS = (DOT, "middot", "enterdot", "enterDot", "183", "b7", "B7")
SEPARATOR = re.compile(
    rf"(?:(?<=[\s>;\u3000-\u9fff])|^)(?:{RENDERED.pattern})(?=[\s<&\u3000-\u9fff]|$)"
)
WORD_EDGE = r"[^\s<>|*\"'`]{0,12}"
WORDS_BEFORE = re.compile(WORD_EDGE + r"\s*$")
WORDS_AFTER = re.compile(r"\s*" + WORD_EDGE)
TAG = re.compile(r"<[^<>]*>")
UNICODE_ESCAPE = re.compile(r"\\u([0-9a-fA-F]{4})")

PACKAGED = {
    ".docx": r"word/(?:document|header\d*|footer\d*|footnotes|endnotes|comments)\.xml",
    ".pptx": r"ppt/(?:slides|notesSlides|charts|diagrams)/[^/]+\.xml",
    ".xlsx": r"xl/(?:sharedStrings|workbook|worksheets/[^/]+)\.xml",
    ".odt": r"content\.xml",
    ".odp": r"content\.xml",
    ".ods": r"content\.xml",
    ".epub": r".+\.x?html?",
}
PARAGRAPH_END = re.compile(r"</(?:w:p|a:p|si|c|text:p|text:h|p|h\d|li|td|title)>")
SHOWN_ATTRIBUTE = re.compile(r'(?:<sheet\b[^>]*\bname|buChar char)="([^"]*)"')
DOCUMENTS = {
    *(".html", ".htm", ".xhtml", ".md", ".mdx", ".markdown", ".svg"),
    *(".rst", ".adoc", ".tex", ".typ", ".rtf", ".pdf", ".ipynb"),
    *PACKAGED,
}
WEB_SOURCES = {
    *(".css", ".scss", ".less", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"),
    *(".vue", ".svelte", ".astro", ".json", ".yaml", ".yml", ".xml"),
}
SCRIPTS = {".py", ".js", ".mjs", ".cjs", ".ts", ".sh", ".fish", ".rb"}
FOREIGN_DIRECTORIES = {
    *(".git", "node_modules", "vendor", "third_party", ".venv", ".system_generated"),
}
AGENT_RECORDS = tuple(
    os.path.realpath(Path.home() / name) + "/"
    for name in (
        *(".claude/projects", ".codex/sessions", ".codex/archived_sessions"),
        *(".grok/sessions", ".gemini/tmp"),
        *(".gemini/antigravity/conversations", ".gemini/antigravity-cli/conversations"),
    )
)
AUTOMOUNTS = ("/home", "/net", "/System/Volumes/Data/home")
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

SEARCH_CALL = re.compile(
    r"(?:^|[;&|!]|\$\(|\b(?:if|while|then|do|xargs|git|time|sudo)\b)"
    r"[ \t]*(?:\w+=\S*[ \t]+)*(?:-\S+[ \t]+)*(?:rg|grep)\b"
    r"(?:'[^'\n]*'|\"[^\"\n]*\"|[^\n;|&'\"])*",
    re.MULTILINE,
)
REPLACED_TEXT = re.compile(
    r"\bs([/|#])(?:\\.|(?!\1)[^\\\n])*(?=\1)"
    r"|\bsd\s+(?:-\S+\s+)*(?:'[^']*'|\"[^\"]*\")"
)
GIT = r"git\s+(?:-[Cc]\s+\S+\s+|--no-pager\s+)*"
IMPORTS_CONTENT = re.compile(
    r"\b(?:curl|wget|aria2c|yt-dlp|tar|unzip|ditto|rsync|cp\s+-\w*[aRr]\w*|wt\s+switch"
    r"|(?:npm|pnpm|yarn|bun|pip|uv|brew|nix)\s+(?:i|install|add|ci|sync|create|dlx)"
    r"|(?:npx|bunx|pnpx)\s+(?:-\S+\s+)*(?:skills|sv|degit|giget|shadcn|create-\S+)"
    r"|s3\s+(?:cp|sync)\s+['\"]?s3://\S*\w|r2\s+object\s+get"
    rf"|{GIT}(?:show|diff)\b[^;&|\n>]*(?<!\d)>(?!\s*/dev/)\s*\S*\w"
    rf"|{GIT}(?:clone|pull|checkout|switch|merge|rebase|stash|restore|reset|revert"
    r"|cherry-pick|apply|am|worktree|submodule|subtree)"
    r"|gh\s+(?:api|repo|run|release\s+download|pr\s+(?:checkout|diff|view)|issue\s+view))\b"
)
REPOSITORY_FLAG = r"(?:(?:-R|--repo)[\s=]\S+\s+)?"
GITHUB_TEXT = (
    rf"\bgh\s+{REPOSITORY_FLAG}(?:pr|issue|release|gist|repo)\s+{REPOSITORY_FLAG}"
    r"(?:create|edit|comment|review|merge|close|reopen|upload)\b"
)
GITHUB_POST = re.compile(
    GITHUB_TEXT
    + r"|\bgh\s+api\b(?=[\s\S]*\s(?:-[fF]|--field|--raw-field|--input"
    + r"|-X\s*(?:POST|PATCH|PUT)|--method[\s=]*(?:POST|PATCH|PUT)))"
)
AS_COMMAND = r"(?:(?<![\w./-])|(?<=bin/))"
UPLOAD = re.compile(
    GITHUB_TEXT
    + rf"|{AS_COMMAND}(?:aws\s+s3|rclone|scp|wrangler|vercel|netlify)(?![\w./-])"
)
DEPLOY = re.compile(
    rf"{AS_COMMAND}(?:aws\s+s3\s+(?:sync|cp\b[^\n;&|]*--recursive)|rclone\s+(?:copy|sync)"
    r"|(?:wrangler|netlify|vercel)(?:@\S+)?\s(?:[^\n;&|]*\s)?(?:deploy|publish)\b"
    r"|vercel(?:@\S+)?(?:\s+--\S+)*\s*(?=$|[;&|)]))",
    re.MULTILINE,
)
SERVER = re.compile(
    r"\b(?:dev|serve|server|start|watch|preview|http\.server|tail|logs?)\b"
)
ASSIGNMENT = re.compile(r"\b(\w+)=['\"]?([^\s'\";&|()]+)")
VARIABLE = re.compile(r"\$\{(\w+)(?::?-([^}]*))?\}|\$(\w+)")
CHANGE_DIRECTORY = re.compile(
    r"(?:^|[;&|(])[ \t]*cd[ \t]+(?:--[ \t]+)?(\"[^\"\n]+\"|'[^'\n]+'|[^\s;&|)]+)",
    re.MULTILINE,
)
SHELL_WORD = re.compile(r"[^\s'\"`;|&<>()=,{}$]+")
ANY_NEIGHBOUR = {"", *"'\"`/|\\\n{}#"}

SIZE_LIMIT = 20_000_000
MINIFIED_LINE = 5_000
WALK_LIMIT = 5_000
WALK_DEPTH = 3
GLOB_LIMIT = 500
PATTERN_LIMIT = 20
WORD_LIMIT = 6_000
LATE_REPORT_SECONDS = 3_600
READ_SECONDS = 5
GLOB_SECONDS = 1
PHASE_SECONDS = 9
MAX_STOP_BLOCKS = 3
SHOWN_DOTS = 12
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
CACHE_NAME = "dotfiles-ban-middot"
RULE = "用户规定产物中不使用间隔号（U+00B7）"
REWRITE = (
    "按语义改成标点、换行或独立元素，不要换成 HTML 实体、转义或其他形近圆点。"
    "只有检测该字符的代码例外，用码点 183 构造它。"
)

Dot = namedtuple("Dot", "where excerpt key before after")
DEADLINE = time.monotonic() + READ_SECONDS
UNREAD, BASELESS, UNSURE = set(), set(), set()


class OutOfTime(Exception):
    pass


def is_late():
    return time.monotonic() > DEADLINE


def seconds_left():
    return max(0.5, DEADLINE - time.monotonic())


def interrupt_after(seconds):
    def interrupt(*_):
        raise OutOfTime

    signal.signal(signal.SIGALRM, interrupt)
    return signal.setitimer(signal.ITIMER_REAL, seconds)[0]


def rendered(text):
    return UNICODE_ESCAPE.sub(lambda m: chr(int(m[1], 16)), RENDERED.sub(DOT, text))


def dot_key(line, before, after):
    words = WORDS_BEFORE.search(before)[0] + DOT + WORDS_AFTER.match(after)[0]
    words = "".join(words.split())
    if words == DOT:
        shown = line if len(line) <= MINIFIED_LINE else before + DOT + after
        words = "".join(TAG.sub(" ", shown).split()).rstrip(",")
        if RENDERED.fullmatch(words):
            words = shown.strip()
    return hashlib.sha256(words.encode()).hexdigest()[:20]


def dots_in(numbered_lines, path):
    is_web = path.suffix.lower() in DOCUMENTS | WEB_SOURCES
    for where, line in numbered_lines:
        if not any(mark in line for mark in MARKS):
            continue
        if len(line) <= MINIFIED_LINE:
            pattern = RENDERED if is_web else LITERAL
        elif is_web:
            pattern = SEPARATOR
        else:
            continue
        for found in pattern.finditer(line):
            before = line[max(0, found.start() - 60) : found.start()]
            after = line[found.end() : found.end() + 60]
            excerpt = " ".join((before[-24:] + found[0] + after[:24]).split())
            yield Dot(
                f"{path}:{where}",
                excerpt,
                dot_key(line, before, after),
                rendered(before)[-1:],
                rendered(after)[:1],
            )


def dots_in_text(text, label):
    dots = dots_in(enumerate(text.splitlines(), 1), Path("message.md"))
    return [dot._replace(where=label) for dot in dots]


def packaged_lines(path):
    with zipfile.ZipFile(path) as package:
        for member in package.namelist():
            if not re.fullmatch(PACKAGED[path.suffix.lower()], member):
                continue
            xml = package.read(member).decode("utf-8", "ignore")
            for paragraph in PARAGRAPH_END.split(xml):
                yield member, TAG.sub("", paragraph)
                for shown in SHOWN_ATTRIBUTE.findall(paragraph):
                    yield member, shown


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
            timeout=seconds_left(),
        ).stdout
    else:
        raw = path.read_bytes()
        if b"\0" in raw[:8192]:
            return
    yield from enumerate(raw.decode("utf-8", "ignore").splitlines(), 1)


def is_exempt(path):
    if FOREIGN_DIRECTORIES & set(path.parts):
        return True
    name = str(path)
    return path.suffix.lower() not in DOCUMENTS and bool(
        name.startswith(AGENT_RECORDS) or TEST_FILE.search(name)
    )


@functools.lru_cache(maxsize=None)
def dots_of_version(path, _changed, _size):
    if is_late():
        UNREAD.add(path)
        return ()
    try:
        return tuple(dots_in(text_lines(path), path))
    except subprocess.TimeoutExpired:
        UNREAD.add(path)
    except (OSError, zipfile.BadZipFile, subprocess.SubprocessError):
        pass
    return ()


def current_dots(path):
    try:
        info = path.stat()
    except OSError:
        return []
    if is_exempt(path) or not stat.S_ISREG(info.st_mode) or info.st_size > SIZE_LIMIT:
        return []
    return list(dots_of_version(path, info.st_ctime_ns, info.st_size))


def committed_dots(path, revision="HEAD"):
    source = git(path.parent, "show", f"{revision}:./{path.name}")
    if is_late():
        BASELESS.add(path)
    return list(dots_in(enumerate(source.splitlines(), 1), path))


def keys(dots):
    return [dot.key for dot in dots]


def report(dots):
    shown = [f"- {dot.where}  {dot.excerpt}" for dot in dots[:SHOWN_DOTS]]
    if len(dots) > SHOWN_DOTS:
        shown.append(f"- 另有 {len(dots) - SHOWN_DOTS} 处")
    return "\n".join(shown)


@functools.lru_cache(maxsize=None)
def git(directory, *args):
    if is_late():
        return ""
    try:
        result = subprocess.run(
            ["git", "-C", str(directory), *args],
            capture_output=True,
            check=False,
            timeout=seconds_left(),
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.decode("utf-8", "ignore") if result.returncode == 0 else ""


def repository_of(directory):
    for candidate in (directory, *directory.parents):
        if os.path.exists(candidate / ".git"):
            return candidate
    return None


def changed_at(path):
    try:
        return path.stat().st_ctime
    except OSError:
        return 0


def is_automounted(path):
    return any(path == root or path.startswith(root + "/") for root in AUTOMOUNTS)


def files_below(directory):
    visited = 0
    for current, folders, files in os.walk(directory):
        here = Path(current)
        is_deepest = len(here.relative_to(directory).parts) >= WALK_DEPTH
        folders[:] = [
            name
            for name in folders
            if not is_deepest
            and name not in FOREIGN_DIRECTORIES
            and not os.path.exists(here / name / ".git")
        ]
        yield from (here / name for name in files)
        visited += len(files) + len(folders)
        if visited > WALK_LIMIT:
            return
        if is_late():
            UNREAD.add(directory)
            return


def files_directly_in(directory):
    with contextlib.suppress(OSError), os.scandir(directory) as entries:
        yield from (directory / entry.name for entry in entries if entry.is_file())


@functools.lru_cache(maxsize=None)
class ShellCommand:
    def __init__(self, text, cwd, started):
        self.text = text
        self.started = started
        self.commits = "commit" in text
        self.is_partial = False
        self.temporary = {Path(tempfile.gettempdir()).resolve(), Path("/private/tmp")}
        self.shared = {*self.temporary, Path.home(), Path("/"), Path("/tmp")}
        expanded = self.expand_variables(cwd)
        tokens = {
            token.replace("\0", " ")
            for token in SHELL_WORD.findall(expanded.replace("\\ ", "\0"))
        }
        self.words = self.path_words(expanded, tokens)
        self.patterns = [
            token
            for token in sorted(tokens)
            if "*" in token and Path(token).suffix.lower() in DOCUMENTS | WEB_SOURCES
        ][:PATTERN_LIMIT]
        self.directories = self.visited_directories(expanded, cwd)

    def expand_variables(self, cwd):
        values = {
            "HOME": str(Path.home()),
            "TMPDIR": tempfile.gettempdir(),
            "PWD": str(cwd),
            **dict(ASSIGNMENT.findall(self.text)),
        }
        text = self.text
        for _ in range(2):
            text = VARIABLE.sub(lambda m: values.get(m[1] or m[3], m[2] or m[0]), text)
        return text

    @staticmethod
    def path_words(text, tokens):
        words = {word for token in tokens for word in re.split(r"[\[\]*?]+", token)}
        for quoted in re.findall(r"'([^'\n]{1,400})'|\"([^\"\n]{1,400})\"", text):
            words.update(quoted)
        paths = sorted(word for word in words if re.search(r"[./~]", word))
        return {
            os.path.expanduser(word)
            for word in paths[:WORD_LIMIT]
            if not is_automounted(word)
        }

    def visited_directories(self, text, cwd):
        found, here = [cwd], cwd
        for target in CHANGE_DIRECTORY.findall(text):
            path = os.path.join(here, os.path.expanduser(target.strip("'\"")))
            if not is_automounted(path) and os.path.isdir(path):
                here = Path(os.path.realpath(path))
                found.append(here)
        for word in sorted(self.words):
            path = os.path.join(cwd, word)
            if not is_automounted(path) and os.path.isdir(path):
                found.append(Path(os.path.realpath(path)))
        found = list(dict.fromkeys(found))[:12]
        scripts = {p.parent for p in self.files_from(found) if p.suffix in SCRIPTS}
        return list(dict.fromkeys([*found, *sorted(scripts)]))[:16]

    def files_from(self, directories):
        files = set()
        for word in self.words:
            for base in directories[:1] if word[0] == "/" else directories:
                if is_late():
                    self.is_partial = True
                    return files
                path = os.path.join(base, word)
                if not is_automounted(path) and os.path.isfile(path):
                    files.add(Path(os.path.realpath(path)))
        return files

    @functools.cached_property
    def named_files(self):
        matches = itertools.chain.from_iterable(
            glob.iglob(os.path.join(base, os.path.expanduser(pattern)))
            for pattern in self.patterns
            for base in self.directories
        )
        matched = set()
        phase_seconds = interrupt_after(GLOB_SECONDS)
        started = time.monotonic()
        try:
            for path in itertools.islice(matches, GLOB_LIMIT):
                if os.path.isfile(path):
                    matched.add(Path(os.path.realpath(path)))
            self.is_partial |= len(matched) == GLOB_LIMIT
        except OutOfTime:
            self.is_partial = True
        finally:
            spent = time.monotonic() - started
            interrupt_after(max(0.1, phase_seconds - spent) if phase_seconds else 0)
        mentioned = self.files_from(self.directories)
        return [*sorted(mentioned), *sorted(matched - mentioned)]

    def revision_before(self, directory):
        if not self.commits:
            return "HEAD"
        age = f"--min-age={int(self.started) - 1}"
        return git(directory, "rev-list", "-1", age, "HEAD").strip() or EMPTY_TREE

    @functools.cached_property
    def neighbouring_files(self):
        return [p for p in self.changed_or_loose_files() if p.suffix != ".jsonl"]

    def changed_or_loose_files(self):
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
            if is_late():
                UNREAD.add(root)
            yield from (root / name for name in names if name)
        for directory in self.directories:
            if directory not in self.shared and not repository_of(directory):
                yield from files_below(directory)

    @functools.cached_property
    def files_in_shared_places(self):
        return [p for p in self.fresh_shared_files() if p.suffix != ".jsonl"]

    def fresh_shared_files(self):
        for directory in self.shared & set(self.directories):
            yield from files_directly_in(directory)
        if "mktemp" not in self.text:
            return
        for parent in self.temporary:
            with contextlib.suppress(OSError), os.scandir(parent) as entries:
                for entry in entries:
                    if (
                        entry.is_dir(follow_symlinks=False)
                        and not entry.name.startswith(CACHE_NAME)
                        and entry.stat().st_birthtime >= self.started
                    ):
                        yield from files_below(parent / entry.name)

    @functools.cached_property
    def written_text(self):
        return SEARCH_CALL.sub("", self.text)

    @functools.cached_property
    def written_keys(self):
        return set(keys(dots_in_text(self.written_text, "")))

    @functools.cached_property
    def written_neighbours(self):
        text = rendered(self.written_text)
        return {
            (text[max(0, m.start() - 1) : m.start()], text[m.end() : m.end() + 1])
            for m in LITERAL.finditer(text)
        }

    def wrote(self, dot):
        return any(
            (before in ANY_NEIGHBOUR or dot.before in ("", before))
            and (after in ANY_NEIGHBOUR or dot.after in ("", after))
            for before, after in self.written_neighbours
        )

    def makes_products(self, path):
        return path.suffix.lower() in DOCUMENTS and not IMPORTS_CONTENT.search(
            self.text
        )


class Session:
    SAVED = ("files", "calls", "notices", "blocks")

    def __init__(self, session_id):
        self.cache = Path(tempfile.gettempdir()) / f"{CACHE_NAME}-{os.getuid()}"
        self.cache.mkdir(mode=0o700, exist_ok=True)
        info = self.cache.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700
        ):
            raise PermissionError(f"unsafe hook cache: {self.cache}")
        name = hashlib.sha256(session_id.encode()).hexdigest()
        self.file = self.cache / f"{name}.json"
        self.files, self.calls, self.notices, self.blocks = {}, {}, {}, {}

    def load(self):
        with contextlib.suppress(OSError, ValueError):
            vars(self).update(json.loads(self.file.read_text()))
        return self

    def __enter__(self):
        self.lock = self.file.with_suffix(".lock").open("w")
        fcntl.flock(self.lock, fcntl.LOCK_EX)
        return self.load()

    def __exit__(self, *_):
        fresh = self.file.with_suffix(".new")
        fresh.write_text(json.dumps({k: getattr(self, k) for k in self.SAVED}))
        fresh.replace(self.file)
        self.lock.close()

    def entry(self, path):
        blank = {"known": [], "pending": False, "owner": "", "written": 0}
        return self.files.setdefault(str(path), blank)

    def is_pending(self, path):
        return self.files.get(str(path), {}).get("pending", False)

    def known(self, path):
        return self.files.get(str(path), {}).get("known", [])

    def allow(self, path, dot_keys):
        merged = Counter(self.known(path)) | Counter(dot_keys)
        if merged:
            self.entry(path)["known"] = sorted(merged.elements())

    def remember(self, path):
        if self.is_pending(path):
            return
        running = [
            call["started"]
            for call in self.calls.values()
            if not call["lasting"]
            or (call["task"] and not SERVER.search(call["command"]))
        ]
        is_fresh = running and changed_at(path) >= min(running)
        self.allow(path, keys(committed_dots(path) if is_fresh else current_dots(path)))

    def unknown_dots(self, path):
        known, unknown = Counter(self.known(path)), []
        for dot in current_dots(path):
            if known[dot.key]:
                known[dot.key] -= 1
            else:
                unknown.append(dot)
        return unknown

    def flag(self, path, owner):
        dots = self.unknown_dots(path)
        if path not in UNREAD:
            self.entry(path).update(pending=bool(dots), owner=owner)
        return dots

    def pending(self, answers_for):
        found = []
        for name, entry in self.files.items():
            if entry["pending"] and answers_for(entry["owner"]):
                found += self.flag(Path(name), entry["owner"])
        return found

    def release(self, answers_for):
        for name, entry in self.files.items():
            if entry["pending"] and answers_for(entry["owner"]):
                self.allow(name, keys(current_dots(Path(name))))
                entry["pending"] = False

    def claimed_by_others(self, call):
        states = [
            {
                "files": {
                    name: entry
                    for name, entry in self.files.items()
                    if entry["owner"] != call["owner"]
                },
                "calls": {
                    call_id: other
                    for call_id, other in self.calls.items()
                    if other["owner"] != call["owner"]
                },
            }
        ]
        for other in self.cache.glob("*.json"):
            with contextlib.suppress(OSError, ValueError):
                if other != self.file and changed_at(other) >= call["started"]:
                    states.append(json.loads(other.read_text()))
        claimed = set()
        for state in states:
            for name, entry in state["files"].items():
                if entry["written"] >= call["started"]:
                    claimed.add(name)
            for other_call in state["calls"].values():
                claimed.update(other_call["paths"])
        return claimed

    def inherit(self, path, call):
        self.allow(path, [k for source in call["sources"] for k in self.known(source)])

    def settle(self, call, sweep=True):
        found = []
        for path in map(Path, call["paths"]):
            if str(path) not in self.files:
                self.inherit(path, call)
            found += self.flag(path, call["owner"])
            self.entry(path)["written"] = time.time()
        if not call["command"]:
            return found
        command = ShellCommand(call["command"], Path(call["cwd"]), call["started"])
        named = dict.fromkeys(command.named_files)
        for path in named:
            if changed_at(path) >= call["started"]:
                trusts = command.makes_products(path)
                found += self.settle_shell_file(path, command, call, trusts, True)
        if not sweep:
            return found
        since, claimed = (
            max(call["started"], call["swept"]),
            self.claimed_by_others(call),
        )
        neighbours = dict.fromkeys(command.files_in_shared_places, False)
        neighbours.update(dict.fromkeys(command.neighbouring_files, True))
        for path, is_own_place in sorted(neighbours.items()):
            if path in named or str(path) in claimed or changed_at(path) < since:
                continue
            trusts = is_own_place and command.makes_products(path)
            found += self.settle_shell_file(path, command, call, trusts, False)
        return found

    def settle_shell_file(self, path, command, call, is_product, is_named):
        if not self.unknown_dots(path):
            return []
        is_new = str(path) not in self.files
        if is_new:
            before = command.revision_before(path.parent)
            self.allow(path, keys(committed_dots(path, before)))
            self.inherit(path, call)
        dots = self.unknown_dots(path)
        is_baseless = (
            path in BASELESS
            or str(path) in call.get("unread", ())
            or (is_new and call.get("partial", False))
        )
        if (not is_product or is_baseless) and not self.is_pending(path):
            if is_baseless:
                foreign = [dot for dot in dots if dot.key not in command.written_keys]
                UNSURE.update([path] if foreign else [])
            else:
                foreign = [dot for dot in dots if not command.wrote(dot)]
            self.allow(path, [*self.known(path), *keys(foreign)])
        if dots and (is_named or any(map(command.wrote, dots))):
            self.entry(path)["written"] = time.time()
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
            self.owner = raw["conversationId"]
            self.session = raw.get("rootConversationId") or self.owner
            call_id = call.get("id")
        else:
            self.tool = raw.get("tool_name") or raw.get("toolName") or ""
            self.input = raw.get("tool_input") or raw.get("toolInput") or {}
            self.owner = raw.get("agent_id") or ""
            self.session = raw.get("session_id") or raw.get("sessionId")
            call_id = raw.get("tool_use_id") or raw.get("toolUseId")
        if self.owner == self.session:
            self.owner = ""
        if self.tool == "call_mcp_tool":
            self.tool = f"{self.input['ServerName']}__{self.input['ToolName']}"
            self.input = self.input.get("Arguments") or {}
        elif set(self.input) == {"tool_name", "tool_input"}:
            self.input = self.input["tool_input"]
        fallback = json.dumps([self.tool, self.input], sort_keys=True)
        self.started = time.time()
        self.call_id = call_id or hashlib.sha256(fallback.encode()).hexdigest()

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

    def background_task(self):
        response = self.raw.get("tool_response")
        if isinstance(response, dict) and response.get("backgroundTaskId"):
            return response["backgroundTaskId"]
        starts_detached = (
            self.input.get("run_in_background")
            or self.input.get("block_until_ms") == 0
            or self.raw.get("isBackgrounded")
        )
        return self.call_id if starts_detached else ""

    def background_tasks(self):
        tasks = self.raw.get("background_tasks") or self.raw.get("backgroundTasks")
        return [task for task in tasks or [] if isinstance(task, dict)]

    def still_runs(self, call):
        if self.raw.get("fullyIdle") is False:
            return True
        return any(
            task.get("id") == call["task"] or task.get("command") == call["command"]
            for task in self.background_tasks()
        )

    def reports_late(self, call):
        return bool(self.raw.get("turn_id") and call["command"])

    def answers_for(self, owner):
        agents_running = self.raw.get("fullyIdle") is False or any(
            task.get("type", "shell") not in ("shell", "monitor")
            for task in self.background_tasks()
        )
        return owner == self.owner or (not self.owner and not agents_running)

    def turn_ended_normally(self):
        if self.antigravity:
            return self.raw.get("terminationReason") == "NO_TOOL_CALL"
        return self.raw.get("reason", "end_turn") == "end_turn"

    def turn(self):
        ids = ("prompt_id", "promptId", "turn_id")
        return next((self.raw[k] for k in ids if self.raw.get(k)), "")

    def continues_after_block(self):
        return bool(
            self.raw.get("stop_hook_active")
            or self.raw.get("stopHookActive")
            or self.raw.get("executionNum")
        )


def outbound_command_dots(event, session):
    command = event.command()
    text = REPLACED_TEXT.sub("", SEARCH_CALL.sub("", command))
    if GITHUB_POST.search(text) and RENDERED.search(text):
        return dots_in_text(text, "命令")
    if DEPLOY.search(text):
        return session.pending(event.answers_for)
    if not UPLOAD.search(text):
        return []
    named = ShellCommand(command, event.cwd, event.started).named_files
    dirty = sorted(filter(session.is_pending, named))
    return [dot for path in dirty for dot in session.flag(path, event.owner)]


def outbound_argument_dots(event, session):
    publishes_files = bool(FILE_PUBLISHERS.search(event.tool))
    if not publishes_files and not REMOTE_WRITE.search(event.tool):
        return []
    found = []
    for text in outgoing_strings(event.input):
        reference = FILE_REFERENCE.fullmatch(text)
        name = reference[1] if reference else text if publishes_files else ""
        path = event.resolve(name) if name and "\0" not in name else None
        if path and os.path.isfile(path):
            if event.tool == "Artifact" or session.is_pending(path):
                found += session.flag(path, event.owner)
        else:
            found += dots_in_text(text, "参数")
    return found


def before_tool(event, session):
    command = event.command()
    outbound = outbound_command_dots if command else outbound_argument_dots
    found = outbound(event, session)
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
    paths = event.written_paths()
    if paths or command:
        sources, is_partial = list(paths), False
        if command:
            shell = ShellCommand(command, event.cwd, event.started)
            sources += shell.named_files
            is_partial = shell.is_partial
        for path in sources:
            session.remember(path)
        session.calls[event.call_id] = {
            "started": event.started,
            "swept": 0,
            "cwd": str(event.cwd),
            "command": command,
            "paths": [str(path) for path in paths],
            "sources": [str(path) for path in sources if session.known(path)],
            "unread": [str(path) for path in sources if path in UNREAD | BASELESS],
            "partial": is_partial,
            "owner": event.owner,
            "task": "",
            "lasting": False,
        }
    return {}


def after_tool(event, session):
    call = session.calls.get(event.call_id)
    if not call:
        return {}
    found = session.settle(call)
    call["task"] = event.background_task()
    if not call["task"]:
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


def settle_open_calls(event, session):
    for call_id, call in list(session.calls.items()):
        if not event.answers_for(call["owner"]):
            continue
        runs, late = event.still_runs(call), event.reports_late(call)
        if call["lasting"] and late:
            if time.time() - call["started"] > LATE_REPORT_SECONDS:
                del session.calls[call_id]
            continue
        session.settle(call, sweep=not (call["lasting"] and runs))
        if not runs and not late:
            del session.calls[call_id]
            continue
        if not call["lasting"] or SERVER.search(call["command"]):
            call["swept"] = time.time()
        call["lasting"] = True


def before_stop(event, session):
    if not event.turn_ended_normally():
        return {}
    settle_open_calls(event, session)
    found = session.pending(event.answers_for)
    blocks = session.blocks.setdefault(event.owner, {"turn": "", "count": 0})
    is_new_turn = not event.continues_after_block() and event.turn() != blocks["turn"]
    if not found or is_new_turn:
        blocks.update(turn=event.turn(), count=0)
    if not found:
        return {}
    if blocks["count"] < MAX_STOP_BLOCKS:
        blocks["count"] += 1
        session.notices.pop(event.raw.get("conversationId"), None)
        return {
            "decision": "continue" if event.antigravity else "block",
            "reason": f"{RULE}，结束前先处理以下位置：\n{report(found)}\n{REWRITE}",
        }
    blocks["count"] = 0
    session.release(event.answers_for)
    remaining = f"已拦截 {MAX_STOP_BLOCKS} 次，以下位置仍含间隔号（U+00B7），不再拦截：\n{report(found)}"
    if event.antigravity:
        session.notices[event.session] = f"{remaining}\n请在回复中告诉用户这些位置。"
        return {}
    return {"systemMessage": remaining}


def disclose_skipped(phase, event, session, output):
    skipped = UNREAD | UNSURE
    if phase == "pre" and event.command():
        skipped = set(filter(session.is_pending, UNREAD))
    if not skipped:
        return output
    shown = [f"- {path}" for path in sorted(skipped)[:SHOWN_DOTS]]
    if len(skipped) > SHOWN_DOTS:
        shown.append(f"- 另有 {len(skipped) - SHOWN_DOTS} 个")
    message = "\n".join(
        [f"间隔号检查超过 {READ_SECONDS} 秒，以下位置没有检查完：", *shown]
    )
    if event.antigravity:
        earlier = session.notices.get(event.raw["conversationId"])
        session.notices[event.raw["conversationId"]] = "\n".join(
            filter(None, [earlier, message])
        )
        return output
    message = "\n".join(filter(None, [output.get("systemMessage"), message]))
    return {**output, "systemMessage": message}


PHASES = {
    "pre": before_tool,
    "post": after_tool,
    "notify": before_model,
    "stop": before_stop,
}


def main():
    phase, raw = sys.argv[1], {}
    interrupt_after(PHASE_SECONDS)
    try:
        raw = json.load(sys.stdin)
        event = Event(raw)
        PHASES[phase](event, Session(event.session).load())
        with Session(event.session) as session:
            output = PHASES[phase](event, session)
            output = disclose_skipped(phase, event, session, output)
    except Exception as error:
        print(f"ban-middot {phase}: {error!r}", file=sys.stderr)
        output = {"systemMessage": f"间隔号检查没有运行（{phase}）：{error!r}"}
        if "conversationId" in raw:
            output = {}
    interrupt_after(0)
    if not output and phase == "pre" and "conversationId" in raw:
        output = {"decision": "allow"}
    print(json.dumps(output, ensure_ascii=False))


if __name__ == "__main__":
    main()
