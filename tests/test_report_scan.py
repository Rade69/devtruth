"""Only the reports that belong to a branch are read in detail, and no report is too old to be found."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from devtruth import work_items

BRANCH = "task/T-7-thing"


class ReportScanTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.git("init", "-q", "-b", "main")
        (self.repo / "src").mkdir()
        (self.repo / "src" / "app.py").write_text("v = 1\n", encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-qm", "Start")
        self.git("switch", "-qc", BRANCH)
        (self.repo / "src" / "app.py").write_text("v = 2\n", encoding="utf-8")
        self.git("commit", "-qam", "Change app")
        self.git("switch", "-q", "main")
        (self.repo / "agent_reports").mkdir()

    def git(self, *args: str) -> None:
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=self.repo, check=True,
                       capture_output=True)

    def report(self, name: str, text: str, mtime: int) -> None:
        path = self.repo / "agent_reports" / name
        path.write_text(text, encoding="utf-8")
        os.utime(path, (mtime, mtime))

    def item(self) -> dict:
        return work_items.collect_work_items(self.repo, branches=[BRANCH], ignore=[])["items"][0]

    def test_claims_are_read_only_from_reports_of_a_listed_branch(self) -> None:
        self.report("T-7-impl.md", "# T-7 impl\nChanged `src/app.py`. OWN-REPORT\n", 2_000_000)
        for n in range(5):
            self.report(f"T-{100 + n}-other.md", f"# T-{100 + n} other\nChanged `x{n}.py`.\n", 1_000_000 + n)
        real = work_items.extract_claimed_paths
        with mock.patch.object(work_items, "extract_claimed_paths", side_effect=real) as read:
            item = self.item()
        self.assertEqual(item["report"]["claimed_files_count"], 1)
        self.assertEqual(item["cross_check"]["files_verified"], 1)
        self.assertEqual(read.call_count, 1)

    def test_a_report_older_than_four_hundred_others_is_found(self) -> None:
        self.report("T-7-impl.md", "# T-7 impl\n", 1_000_000)
        for n in range(401):
            self.report(f"note-{n}.md", "# note\n", 2_000_000 + n)
        self.assertEqual(self.item()["report"]["path"], "agent_reports/T-7-impl.md")
        self.assertEqual(work_items.resolve_branch_target(self.repo, "T-7"), BRANCH)


if __name__ == "__main__":
    unittest.main()
