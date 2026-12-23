import importlib.util
from pathlib import Path
import re
import subprocess
import unittest


HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
spec = importlib.util.spec_from_file_location("guard", HERE / "guard.py")
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)

OVERLAY_TERMS = re.compile(r"lody", re.IGNORECASE)
SHARED_ROOTS = ["agents/AGENTS.md", "agents/pstack", "agents/skills"]


def distributed_files():
    roots = sorted({*guard.link_map(REPO).values(), *SHARED_ROOTS})
    listed = subprocess.check_output(
        ["git", "-C", str(REPO), "ls-files", "-coz", "--exclude-standard", "--", *roots], text=True)
    return sorted({REPO / name for name in listed.split("\0") if name and (REPO / name).is_file()})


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
