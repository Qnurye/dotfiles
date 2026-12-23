#!/usr/bin/env python3
"""Restore managed symlinks after applications replace them with plain files."""

import argparse
import fcntl
import json
import logging
import os
from pathlib import Path
import plistlib
import select
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid


LABEL = "es.qnury.dotfiles-link-guard"
LOG = logging.getLogger(LABEL)


PSTACK_SKILLS = "agents/pstack/skills"
SKILL_SOURCES = ("agents/skills", PSTACK_SKILLS)


def manifest(repo):
    return json.loads((repo / "tools/symlink-guard/links.json").read_text())


def pstack_skills(repo):
    root = repo / PSTACK_SKILLS
    return sorted(path.name for path in root.iterdir() if path.is_dir()) if root.is_dir() else []


def link_map(repo):
    data = manifest(repo)
    links = dict(data["links"])
    for root in data["skillRoots"]:
        for name in pstack_skills(repo):
            links[f"{root}/{name}"] = f"{PSTACK_SKILLS}/{name}"
        for name in data["skills"]:
            links[f"{root}/{name}"] = f"agents/skills/{name}"
    return links


def manifest_paths(repo):
    links = repo / "tools/symlink-guard/links.json"
    return {links, links.parent, nearest_directory(repo / PSTACK_SKILLS)}


def nearest_directory(path):
    while not path.is_dir():
        path = path.parent
    return path


def fingerprint(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    result = (info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    if stat.S_ISDIR(info.st_mode):
        return result, tuple((p.name, fingerprint(p)) for p in sorted(path.iterdir()))
    return result


def atomic_write(path, content, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def copy_path(source, destination):
    if source.is_symlink():
        destination.symlink_to(os.readlink(source))
    elif source.is_dir():
        shutil.copytree(source, destination, symlinks=True)
    else:
        shutil.copy2(source, destination)


def points_to(destination, source):
    try:
        return destination.is_symlink() and destination.resolve() == source.resolve()
    except (OSError, RuntimeError):
        return False


class FileEvents:
    def __init__(self):
        self.queue = select.kqueue()
        self.changes = (select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND | select.KQ_NOTE_DELETE
                        | select.KQ_NOTE_RENAME | select.KQ_NOTE_REVOKE)
        self.descriptors = {}
        self.interrupted, interrupt = os.pipe()
        os.set_blocking(interrupt, False)
        signal.set_wakeup_fd(interrupt)
        self.queue.control([select.kevent(self.interrupted, select.KQ_FILTER_READ, select.KQ_EV_ADD)], 0)

    def current(self, path):
        try:
            return os.path.samestat(os.fstat(self.descriptors[path]), os.stat(path))
        except FileNotFoundError:
            return False

    def watch(self, paths):
        for path in [path for path in self.descriptors if path not in paths or not self.current(path)]:
            os.close(self.descriptors.pop(path))
        added = set()
        for path in paths - self.descriptors.keys():
            try:
                descriptor = os.open(path, os.O_EVTONLY)
            except FileNotFoundError:
                continue
            self.descriptors[path] = descriptor
            self.queue.control([select.kevent(descriptor, select.KQ_FILTER_VNODE,
                                              select.KQ_EV_ADD | select.KQ_EV_CLEAR, self.changes)], 0)
            added.add(path)
        return added

    def wait(self, timeout):
        fired = {event.ident for event in self.queue.control(None, 64, timeout)}
        return {path for path, descriptor in self.descriptors.items() if descriptor in fired}


class Guard:
    def __init__(self, repo, home, state, settle=2.0, links=None):
        self.repo = repo.resolve()
        self.home = home.resolve()
        self.state = state
        self.settle = settle
        self.links = link_map(self.repo) if links is None else links
        self.skill_roots = manifest(self.repo)["skillRoots"] if links is None else []
        self.pending = {}
        self.failed = {}

    def reload(self):
        links, skill_roots = link_map(self.repo), manifest(self.repo)["skillRoots"]
        if links == self.links and skill_roots == self.skill_roots:
            return
        self.links, self.skill_roots = links, skill_roots
        self.pending.clear()
        self.failed.clear()
        self.prune()

    def backup(self, source, relative, category):
        location = self.state / "backups" / f"{time.time_ns()}-{uuid.uuid4().hex[:8]}"
        destination = location / category / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        copy_path(source, destination)
        return destination

    @staticmethod
    def plan_merge(replacement, source):
        operations = []

        def plan(incoming, original):
            for entry in sorted(incoming.iterdir()):
                target = original / entry.name
                if entry.is_symlink() and entry.resolve() == target.resolve():
                    continue
                if entry.is_symlink() or target.is_symlink():
                    raise ValueError(f"Directory import contains a symlink: {entry} -> {target}")
                if entry.is_dir():
                    if target.exists() and not target.is_dir():
                        raise ValueError(f"Directory/file conflict: {target}")
                    operations.append((entry, target, True))
                    plan(entry, target)
                elif entry.is_file():
                    if target.exists() and not target.is_file():
                        raise ValueError(f"File/directory conflict: {target}")
                    operations.append((entry, target, False))
                else:
                    raise ValueError(f"Unsupported file type: {entry}")

        plan(replacement, source)
        return operations

    def merge_directory(self, replacement, source):
        for entry, target, directory in self.plan_merge(replacement, source):
            if directory:
                target.mkdir(exist_ok=True)
            else:
                if not target.exists() or entry.read_bytes() != target.read_bytes():
                    mode = target.stat().st_mode & 0o777 if target.exists() else 0o600
                    atomic_write(target, entry.read_bytes(), mode)

    def repair(self, relative, source_relative, expected):
        destination = self.home / relative
        source = (self.repo / source_relative).resolve(strict=True)
        if not source.is_relative_to(self.repo):
            raise ValueError(f"Source outside repository: {source}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        parent = destination.parent.resolve()
        if parent.is_relative_to(self.repo):
            raise ValueError(f"Parent resolves into repository: {destination}")
        if not parent.is_relative_to(self.home):
            raise ValueError(f"Parent outside home: {destination}")
        if fingerprint(destination) != expected:
            return False

        incoming = None
        if expected is not None and not destination.is_symlink():
            if destination.is_dir() and source.is_dir():
                self.plan_merge(destination, source)
            elif not (destination.is_file() and source.is_file()):
                raise ValueError(f"Replacement/source type mismatch: {destination}")
            incoming = self.backup(destination, relative, "replacement")
            if fingerprint(destination) != expected:
                return False
            self.backup(source, source_relative, "source")
            if source.is_dir():
                self.merge_directory(incoming, source)
            else:
                content = incoming.read_bytes()
                if source.read_bytes() != content:
                    atomic_write(source, content, source.stat().st_mode & 0o777)
        elif destination.is_symlink():
            self.backup(destination, relative, "link")

        if fingerprint(destination) != expected:
            return False
        temporary = destination.parent / f".{destination.name}.{uuid.uuid4().hex}.link"
        try:
            temporary.symlink_to(source, target_is_directory=source.is_dir())
            if incoming is not None and destination.is_dir():
                # Directories cannot be replaced atomically with a symlink. Retain
                # the original tree so open writers can never lose their inode.
                retained = self.state / "backups" / f"{time.time_ns()}-original" / relative
                retained.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(destination), retained)
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)
        LOG.info("Restored %s -> %s%s", destination, source,
                 f"; imported replacement, backup: {incoming}" if incoming else "")
        return True

    def prune(self):
        sources = [self.repo / source for source in SKILL_SOURCES]
        for root in self.skill_roots:
            directory = self.home / root
            if not directory.is_dir():
                continue
            for entry in directory.iterdir():
                if not entry.is_symlink() or entry.exists():
                    continue
                target = Path(os.path.realpath(entry))
                if any(target.is_relative_to(source) for source in sources):
                    entry.unlink()
                    LOG.info("Removed %s; its skill no longer exists", entry)

    def folders(self):
        nearest = {}
        for relative in self.links:
            parent = (self.home / relative).parent
            if parent not in nearest:
                nearest[parent] = nearest_directory(parent)
        return nearest

    def watched_paths(self):
        watched = set(self.folders().values())
        for path in list(watched):
            watched.update(parent for parent in path.parents if parent.is_relative_to(self.home))
        return watched

    def affected(self, changed):
        folders = self.folders()
        return {relative for relative in self.links if folders[(self.home / relative).parent] in changed}

    def unsettled(self):
        return self.pending.keys() | self.failed.keys()

    def wait_time(self, now=None):
        now = time.monotonic() if now is None else now
        due = [self.failed[relative][1] if relative in self.failed else self.pending[relative][1] + self.settle
               for relative in self.unsettled()]
        return max(0, min(due) - now) if due else None

    def scan(self, now=None, relatives=None):
        now = time.monotonic() if now is None else now
        errors = 0
        # Import older aliases first so the most recent AGENTS.md edit wins.
        def modified(item):
            try:
                return (self.home / item[0]).lstat().st_mtime_ns
            except OSError:
                return 0

        links = [item for item in self.links.items() if relatives is None or item[0] in relatives]
        for relative, source_relative in sorted(links, key=modified):
            destination = self.home / relative
            source = self.repo / source_relative
            signature = None
            try:
                if points_to(destination, source):
                    self.pending.pop(relative, None)
                    self.failed.pop(relative, None)
                    continue
                signature = fingerprint(destination)
                failure = self.failed.get(relative)
                if failure and failure[0] == signature and now < failure[1]:
                    continue
                self.failed.pop(relative, None)
                previous = self.pending.get(relative)
                if previous is None or previous[0] != signature:
                    self.pending[relative] = (signature, now)
                    if self.settle:
                        continue
                elif now - previous[1] < self.settle:
                    continue
                if self.repair(relative, source_relative, signature):
                    self.pending.pop(relative, None)
            except (OSError, ValueError, RuntimeError) as error:
                errors += 1
                self.failed[relative] = (signature, now + 60)
                LOG.error("Cannot repair %s: %s", destination, error)
        return errors


def launch_agent(repo, home, interpreter):
    return {
        "Label": LABEL,
        "ProgramArguments": [str(interpreter), str(repo / "tools/symlink-guard/guard.py"),
                             "watch", "--repo", str(repo), "--home", str(home)],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ProcessType": "Background",
        "ThrottleInterval": 5,
        "StandardOutPath": str(home / ".local/state/dotfiles-link-guard/stdout.log"),
        "StandardErrorPath": str(home / ".local/state/dotfiles-link-guard/stderr.log"),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["watch", "repair", "install"])
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--home", type=Path, default=Path.home())
    parser.add_argument("--state", type=Path)
    parser.add_argument("--interval", type=float, default=1.0)
    parser.add_argument("--settle", type=float, default=2.0)
    args = parser.parse_args()
    if args.interval <= 0 or args.settle < 0:
        parser.error("interval must be positive; settle must be nonnegative")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    repo, home = args.repo.resolve(), args.home.resolve()
    state = args.state or home / ".local/state/dotfiles-link-guard"
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    if args.action == "install":
        if sys.platform != "darwin":
            parser.error("install requires macOS launchd")
        plist = home / f"Library/LaunchAgents/{LABEL}.plist"
        interpreter = Path("/run/current-system/sw/bin/python3")
        if not interpreter.is_file():
            interpreter = Path(sys.executable)
        atomic_write(plist, plistlib.dumps(launch_agent(repo, home, interpreter)), 0o644)
        domain = f"gui/{os.getuid()}"
        subprocess.run(["launchctl", "bootout", "--wait", f"{domain}/{LABEL}"], capture_output=True)
        subprocess.run(["launchctl", "enable", f"{domain}/{LABEL}"], check=True)
        subprocess.run(["launchctl", "bootstrap", domain, str(plist)], check=True)
        LOG.info("Installed %s", plist)
        return 0
    with (state / "guard.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            LOG.error("Another watcher or repair is running")
            return 1
        guard = Guard(repo, home, state, args.settle)
        if args.action == "repair":
            guard.prune()
            guard.scan()
            time.sleep(args.settle)
            return int(guard.scan() != 0 or bool(guard.pending))
        running = True

        def stop(signum, frame):
            nonlocal running
            running = False

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        LOG.info("Watching %d links in %s", len(guard.links), home)
        events = FileEvents()
        events.watch(guard.watched_paths() | manifest_paths(repo))
        guard.prune()
        guard.scan()
        while running:
            changed = events.wait(guard.wait_time())
            if not running:
                break
            if changed:
                time.sleep(args.interval)
                changed |= events.wait(0)
            if changed & manifest_paths(repo):
                try:
                    guard.reload()
                    changed |= guard.watched_paths()
                except (OSError, ValueError) as error:
                    LOG.error("Cannot reload managed links: %s", error)
            changed |= events.watch(guard.watched_paths() | manifest_paths(repo))
            guard.scan(relatives=guard.affected(changed) | guard.unsettled())
    return 0


if __name__ == "__main__":
    sys.exit(main())
