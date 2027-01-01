"""Reports and task files committed on a branch are found in its worktree, also when run from the main folder."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from devtruth.evidence import build_evidence
from devtruth.gate import evaluate_gate, evaluate_gate_all
from devtruth.work_items import collect_work_items

BRANCH = "task/T-7-thing"


class WorktreeReportTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = self.tmp / "repo"
        self.wt = self.tmp / "wt"
        self.repo.mkdir()
        self.git(self.repo, "init", "-q", "-b", "main")
        self.write(self.repo, "src/app.py", "v = 1\n")
        self.write(self.repo, "agent_reports/T-1-old.md", "# T-1 old\n")
        self.commit(self.repo, "Start")
        self.git(self.repo, "worktree", "add", "-q", str(self.wt), "-b", BRANCH)
        self.write(self.wt, "src/app.py", "v = 2\n")
        self.commit(self.wt, "Change app")

    def git(self, cwd: Path, *args: str) -> str:
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                              capture_output=True, text=True, encoding="utf-8").stdout.strip()

    def write(self, root: Path, rel: str, text: str) -> Path:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def commit(self, cwd: Path, subject: str) -> None:
        self.git(cwd, "add", "-A")
        self.git(cwd, "commit", "-qm", subject)

    def report(self, root: Path, name: str = "T-7-impl.md", words: str = "BRANCH-WORDS") -> None:
        sha = self.git(self.wt, "rev-parse", "--short=9", "HEAD")
        self.write(root, f"agent_reports/{name}",
                   f"---\nagent: pi-1\n---\n# T-7 {words}\nBranch `{BRANCH}`. Commit `{sha}` changed `src/app.py`.\n")

    def item(self) -> dict:
        return collect_work_items(self.repo, branches=[BRANCH], ignore=[])["items"][0]

    def test_report_committed_on_the_branch_is_found_from_the_main_folder(self) -> None:
        self.report(self.wt)
        self.write(self.wt, "agent_reports/T-7-task-contract.md", "# T-7 do the thing\nCONTRACT-WORDS\n")
        self.commit(self.wt, "Add report")
        self.write(self.repo, ".devtruth/config.json", '{"task_globs": ["agent_reports/*task-contract*.md"]}')
        item = self.item()
        self.assertEqual(item["report"]["path"], "agent_reports/T-7-impl.md")
        self.assertEqual(item["task_file"], "agent_reports/T-7-task-contract.md")
        gate = evaluate_gate(self.repo, BRANCH)
        check = next(c for c in gate["checks"] if c["name"] == "report")
        self.assertIn(check["status"], ("pass", "warn"), check)
        self.assertNotIn("does not exist", str(check).lower())
        self.assertEqual([r["branch"] for r in evaluate_gate_all(self.repo)["rows"]], [BRANCH])
        packet = build_evidence(self.repo, BRANCH)
        self.assertIn("BRANCH-WORDS", packet)
        self.assertIn("CONTRACT-WORDS", packet)

    def test_uncommitted_report_in_the_worktree_is_found(self) -> None:
        self.report(self.wt)
        self.assertEqual(self.item()["report"]["path"], "agent_reports/T-7-impl.md")

    def test_the_branch_version_of_a_report_wins_over_the_main_folder(self) -> None:
        self.report(self.repo, words="MAIN-WORDS")
        self.assertIn("MAIN-WORDS", self.item()["title"])
        self.report(self.wt)
        self.commit(self.wt, "Update report")
        self.assertIn("BRANCH-WORDS", self.item()["title"])

    @unittest.skipIf(os.name == "nt", "links need special rights on Windows")
    def test_a_link_out_of_the_worktree_is_not_read(self) -> None:
        secret = self.write(self.tmp, "secret.md", f"# T-7 SECRET\nBranch `{BRANCH}`.\n")
        (self.wt / "agent_reports" / "T-7-impl.md").symlink_to(secret)
        self.commit(self.wt, "Add link")
        self.assertIsNone(self.item()["report"])
        self.assertNotIn("SECRET", build_evidence(self.repo, BRANCH))


if __name__ == "__main__":
    unittest.main()
