import fcntl
import hashlib
import io
import json
import os
import platform
import re
import runpy
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from pathlib import Path
from urllib.request import Request, urlopen

RAW = "https://raw.githubusercontent.com/Qnurye/dotfiles"
INBOX_DIGEST = "dc4898418bb223032196a6d1a4d3f61e7a1a755a0a26aa719e0410c8eabba705"
HOOKS = {
    "ban-middot": "cdde2e3e7acd37c4538906da93d77614cfef450a67269bbd9744bc3e923e24f8",
    "clean-comments": "8077dceedc789241eb82a6b89d3182a035e185d01e6b9baddd91284f13c824e9",
}
AST_GREP_VERSION = "0.42.1"
AST_GREP = {
    "x86_64": (
        "x64",
        "eb8e7b3da46e0684853da0a6dd2b0aa26ad8bc66cf6a8ca1650c6f924412d905",
    ),
    "aarch64": (
        "arm64",
        "61bb9fabf74a595572c6486a511988d68ffc994ae37d7b16c1efe21cb762ac9b",
    ),
}
PHASES = {
    "PreToolUse": "pre",
    "PostToolUse": "post",
    "PostToolUseFailure": "post",
    "Stop": "stop",
    "SubagentStop": "stop",
}


def digest(content):
    return hashlib.sha256(content).hexdigest()


def download(url, limit=256 * 1024):
    request = Request(url, headers={"Cache-Control": "no-cache"})
    with urlopen(request, timeout=18) as response:
        if response.geturl() != url:
            raise ValueError("Unexpected download redirect")
        data = response.read(limit + 1)
    if not data or len(data) > limit:
        raise ValueError("Invalid download size")
    return data


def write(path, data, mode=0o600):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            temp.chmod(mode)
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def install_parser(cache):
    directory = cache / "ast-grep" / AST_GREP_VERSION
    binary = directory / "ast-grep"
    if platform.system() != "Linux":
        if not shutil.which("ast-grep"):
            raise RuntimeError("Missing ast-grep")
        return
    arch, expected = AST_GREP[platform.machine()]
    if not binary.exists() or digest(binary.read_bytes()) != expected:
        package = f"cli-linux-{arch}-gnu"
        url = f"https://registry.npmjs.org/@ast-grep/{package}/-/{package}-{AST_GREP_VERSION}.tgz"
        data = download(url, 24 * 1024 * 1024)
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            member = archive.getmember("package/ast-grep")
            if not member.isfile() or member.size > 64 * 1024 * 1024:
                raise ValueError("Unexpected parser package")
            executable = archive.extractfile(member).read()
        if digest(executable) != expected:
            raise ValueError("Unexpected parser digest")
        write(binary, executable, 0o700)
    subprocess.run([binary, "--version"], check=True, timeout=5, capture_output=True)


def parse_profile(data):
    profile = tomllib.loads(data.decode("utf-8"))
    if profile["version"] != 1:
        raise ValueError("Unsupported cloud profile")
    for section in ("shared", "claude"):
        value = profile[section]["instructions"]
        if not isinstance(value, str) or not value.strip():
            raise ValueError("Missing instructions")
    hooks = profile["shared"]["hooks"]
    if not isinstance(hooks, list) or set(hooks) - HOOKS.keys():
        raise ValueError("Unknown quality hook")
    for name, body in profile["claude"].get("skills", {}).items():
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name) or len(name) > 64:
            raise ValueError("Invalid skill name")
        if not isinstance(body, str) or not body.startswith("---\n"):
            raise ValueError("Missing skill frontmatter")
    return profile


def stage_skills(skills, cache):
    managed = cache / "skills"
    target = Path.home() / ".claude" / "skills"
    if not skills and not managed.exists():
        return False
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    managed.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in skills:
        link = target / name
        if link.is_symlink():
            if link.readlink() != managed / name:
                raise ValueError("Skill name already in use")
        elif link.exists():
            raise ValueError("Skill name already in use")
    for name, body in skills.items():
        write(managed / name / "SKILL.md", body.encode())
        link = target / name
        if not link.is_symlink():
            link.symlink_to(managed / name, target_is_directory=True)
    for folder in managed.iterdir():
        link = target / folder.name
        if (
            folder.name not in skills
            and link.is_symlink()
            and link.readlink() == folder
        ):
            link.unlink()
    return True


def verified_hook(folder, name):
    path = folder / (name + ".py")
    if digest(path.read_bytes()) != HOOKS[name]:
        raise ValueError("Invalid quality hook")
    return path


def start(event, cache, runtime, state, revision):
    with (cache / "bootstrap.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if state.is_file():
            data = state.read_bytes()
        else:
            if event.get("source") in ("compact", "resume"):
                raise RuntimeError("Missing session profile")
            url = f"{RAW}/main/cloud/profile.toml?v={secrets.token_hex(8)}"
            data = download(url)
        profile = parse_profile(data)
        hooks = profile["shared"]["hooks"]
        for name in hooks:
            path = runtime / (name + ".py")
            if not path.exists() or digest(path.read_bytes()) != HOOKS[name]:
                source = download(f"{RAW}/{revision}/agents/hooks/{name}.py")
                if digest(source) != HOOKS[name]:
                    raise ValueError("Unexpected hook digest")
                write(path, source)
        if "clean-comments" in hooks:
            install_parser(cache)
        reload_skills = stage_skills(profile["claude"].get("skills", {}), cache)
        version = f"Cloud profile {digest(data)[:12]} / runtime {revision[:12]}"
        context = "\n\n".join(
            [version]
            + [profile[k]["instructions"].strip() for k in ("shared", "claude")]
        )
        write(state, data)
    output = {"hookEventName": "SessionStart", "additionalContext": context}
    if reload_skills:
        output["reloadSkills"] = True
    return {"systemMessage": version, "hookSpecificOutput": output}


def quality(event, cache, runtime, state):
    hooks = parse_profile(state.read_bytes())["shared"]["hooks"]
    kind = event["hook_event_name"]
    phase = PHASES[kind]
    notice = {}
    tool = event.get("tool_name", "")
    if (
        "clean-comments" in hooks
        and tool in ("Write", "Edit")
        and kind != "PostToolUseFailure"
    ):
        if platform.system() == "Linux":
            directory = cache / "ast-grep" / AST_GREP_VERSION
            if not (directory / "ast-grep").is_file():
                raise RuntimeError("Missing parser")
            os.environ["PATH"] = str(directory) + os.pathsep + os.environ["PATH"]
        cleaner = runpy.run_path(str(verified_hook(runtime, "clean-comments")))
        cleaner["LANG"][".swift"] = "Swift"
        notice = cleaner["handle"](event, phase)
    if "ban-middot" not in hooks or (
        phase != "stop"
        and not (
            tool in ("Write", "Edit", "Bash", "NotebookEdit")
            or tool.startswith("mcp__")
        )
    ):
        return notice
    checker = verified_hook(runtime, "ban-middot")
    result = subprocess.run(
        [sys.executable, "-IB", checker, phase],
        input=json.dumps(event),
        text=True,
        capture_output=True,
        timeout=15,
        check=True,
    )
    output = json.loads(result.stdout)
    if notice:
        details = output.setdefault("hookSpecificOutput", {"hookEventName": kind})
        messages = [
            notice["hookSpecificOutput"]["additionalContext"],
            details.get("additionalContext"),
        ]
        details["additionalContext"] = "\n".join(filter(None, messages))
    return output


def inbox_handler(runtime, revision, startup):
    path = runtime / "inbox.py"
    if startup and not path.exists():
        data = download(f"{RAW}/{revision}/cloud/inbox.py")
        if digest(data) != INBOX_DIGEST:
            raise ValueError("Unexpected inbox code")
        write(path, data)
    if digest(path.read_bytes()) != INBOX_DIGEST:
        raise ValueError("Invalid inbox code")
    return runpy.run_path(str(path))["handle"]


def run(event, cache, revision, inbox_url=None):
    session = event["session_id"]
    if not session:
        raise ValueError("Missing session ID")
    runtime = cache / revision
    state = runtime / "sessions" / (digest(session.encode()) + ".toml")
    kind = event["hook_event_name"]
    startup = kind == "SessionStart"
    handle = inbox_handler(runtime, revision, startup) if inbox_url else None
    mailbox = state.with_suffix(".inbox")
    if kind == "PreToolUse" and handle:
        gate = handle(event, {}, mailbox, inbox_url)
        if gate:
            return gate
    if startup:
        output = start(event, cache, runtime, state, revision)
    elif kind in PHASES:
        output = quality(event, cache, runtime, state)
    else:
        output = {}
    if not handle or kind == "PreToolUse":
        return output
    return handle(event, output, mailbox, inbox_url)
