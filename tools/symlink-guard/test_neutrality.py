import importlib.util
from pathlib import Path
import re
import unittest


HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
spec = importlib.util.spec_from_file_location("guard", HERE / "guard.py")
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)

OVERLAY_TERMS = re.compile(r"lody", re.IGNORECASE)
SHARED_ROOTS = ["agents/AGENTS.md", "agents/pstack", "agents/skills"]


def distributed_files():
    roots = {REPO / source for source in guard.link_map(REPO).values()}
    roots.update(REPO / root for root in SHARED_ROOTS)
    files = set()
    for root in roots:
        files.update(path for path in ([root] if root.is_file() else root.rglob("*"))
                     if path.is_file() and "node_modules" not in path.parts)
    return sorted(files)


class NeutralityTests(unittest.TestCase):
    def test_distributed_configuration_names_no_overlay(self):
        offenders = [
            str(path.relative_to(REPO))
            for path in distributed_files()
            if OVERLAY_TERMS.search(path.read_bytes().decode(errors="ignore"))
        ]
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
