"""The overview counts unreported files the way `check-report` does."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from devtruth.report_audit import audit_report
from devtruth.work_items import collect_work_items

BRANCH = "feature/thing"


class UnreportedFilesTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.git("init", "-q", "-b", "main")
        self.write("src/moved_from.py", "x = 1\n" * 20)
        self.commit("Start")
        self.write("src/older.py", "y = 1\n")
        self.older = self.commit("Work that is already on main")
        self.git("switch", "-qc", BRANCH)
        self.write("src/app.py", "v = 2\n")
        self.git("mv", "src/moved_from.py", "src/moved_to.py")
        self.own = self.commit("Change app")
        self.write("agent_reports/thing.md",
                   f"# thing\nBranch `{BRANCH}`. Commits `{self.older}` `{self.own}`.\n"
                   "Changed `src/app.py` and `src/moved_to.py`.\n")

    def git(self, *args: str) -> str:
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=self.repo, check=True,
                              capture_output=True, text=True, encoding="utf-8").stdout.strip()

    def write(self, rel: str, text: str) -> None:
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def commit(self, subject: str) -> str:
        self.git("add", "-A", "src")
        self.git("commit", "-qm", subject)
        return self.git("rev-parse", "--short=9", "HEAD")

    def cross(self) -> dict:
        return collect_work_items(self.repo, branches=[BRANCH], ignore=[])["items"][0]["cross_check"]

    def test_files_of_a_listed_commit_that_is_already_on_main_are_not_unreported(self) -> None:
        cross = self.cross()
        self.assertEqual((cross["unreported_count"], cross["unreported_sample"]), (0, []))
        self.assertEqual(cross["files_verified"], 2)
        audit = audit_report(self.repo, Path("agent_reports/thing.md"), branch=BRANCH)
        self.assertEqual(audit["unreported_changes"], [])

    def test_merged_branch_is_still_checked_against_its_commits(self) -> None:
        self.git("switch", "-q", "main")
        self.git("merge", "-q", "--ff-only", BRANCH)
        self.assertEqual(self.cross()["files_verified"], 2)


if __name__ == "__main__":
    unittest.main()
