"""Without a config file, task contracts kept next to the reports are found as tasks."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from devtruth.work_items import collect_work_items

BRANCH = "task/T-7-thing"


class DefaultTaskGlobTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.git("init", "-q", "-b", "main")
        self.git("commit", "-qm", "Start", "--allow-empty")
        self.git("branch", BRANCH)

    def git(self, *args: str) -> None:
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=self.repo, check=True,
                       capture_output=True)

    def item(self, *names: str) -> dict:
        for name in names:
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# T-7 do the thing\n", encoding="utf-8")
        return collect_work_items(self.repo, branches=[BRANCH], ignore=[])["items"][0]

    def test_a_contract_among_the_reports_is_a_task_not_a_report(self) -> None:
        item = self.item("agent_reports/T-7-task-contract.md")
        self.assertEqual(item["task_file"], "agent_reports/T-7-task-contract.md")
        self.assertIsNone(item["report"])

    def test_a_review_of_a_contract_stays_a_report(self) -> None:
        self.assertIsNone(self.item("agent_reports/T-7-task-contract-review.md")["task_file"])

    def test_the_task_folder_still_works(self) -> None:
        self.assertEqual(self.item("docs/agent-tasks/T-7.md")["task_file"], "docs/agent-tasks/T-7.md")


if __name__ == "__main__":
    unittest.main()
