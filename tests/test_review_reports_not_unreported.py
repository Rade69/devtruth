"""A reviewer's report on the branch is not something the implementer failed to report."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from devtruth.report_audit import audit_report
from devtruth.work_items import collect_work_items

BRANCH = "task/T-7-thing"
OTHERS = ["agent_reports/T-7-claude-review.md", "agent_reports/sub/second-opinion.md"]
STILL_LISTED = ["agent_reports/notes.md", "docs/review.md"]


class ReviewReportTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.git("init", "-q", "-b", "main")
        self.git("commit", "-qm", "Start", "--allow-empty")
        self.git("switch", "-qc", BRANCH)
        self.write("src/app.py", "v = 2\n")
        self.write("agent_reports/T-7-impl.md", "# T-7 impl\nChanged `src/app.py`.\n")
        self.write(OTHERS[0], "# T-7 review\n")
        self.write(OTHERS[1], "---\nreport_type: review\n---\n# second opinion\n")
        self.write(STILL_LISTED[0], "# notes\n")
        self.write(STILL_LISTED[1], "# review\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "Change app")

    def git(self, *args: str) -> None:
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=self.repo, check=True,
                       capture_output=True)

    def write(self, rel: str, text: str) -> None:
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def check(self) -> None:
        cross = collect_work_items(self.repo, branches=[BRANCH], ignore=[])["items"][0]["cross_check"]
        self.assertEqual(sorted(cross["unreported_sample"]), STILL_LISTED)
        self.assertEqual(cross["unreported_ignored"], 2)
        audit = audit_report(self.repo, Path("agent_reports/T-7-impl.md"), branch=BRANCH)
        self.assertEqual(audit["unreported_changes"], STILL_LISTED)

    def test_review_reports_are_not_counted_as_unreported(self) -> None:
        self.check()

    def test_also_when_the_branch_is_not_checked_out(self) -> None:
        self.git("switch", "-q", "main")
        self.write("agent_reports/T-7-impl.md", "# T-7 impl\nChanged `src/app.py`.\n")
        self.check()


if __name__ == "__main__":
    unittest.main()
