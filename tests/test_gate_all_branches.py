"""`gate --all` looks at every branch and shows a worktree branch that has no report."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from devtruth.gate import evaluate_gate_all


class GateAllBranchTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.git(self.repo, "init", "-q", "-b", "main")
        self.git(self.repo, "commit", "-qm", "Start", "--allow-empty")

    def git(self, cwd: Path, *args: str) -> None:
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                       capture_output=True)

    def branch(self, name: str, worktree: bool) -> None:
        where = self.tmp / name.replace("/", "-") if worktree else self.repo
        if worktree:
            self.git(self.repo, "worktree", "add", "-q", str(where), "-b", name)
        else:
            self.git(where, "switch", "-qc", name)
        (where / "app.py").write_text(f"v = '{name}'\n", encoding="utf-8")
        self.git(where, "add", "app.py")
        self.git(where, "commit", "-qm", "Change app")
        if not worktree:
            self.git(where, "switch", "-q", "main")

    def test_a_worktree_branch_without_a_report_is_listed_as_not_ready(self) -> None:
        self.branch("feature/quiet", worktree=True)
        self.branch("feature/parked", worktree=False)
        rows = evaluate_gate_all(self.repo)["rows"]
        self.assertEqual([(r["branch"], r["verdict"]) for r in rows], [("feature/quiet", "NOT_READY")])
        self.assertIn("report", rows[0]["primary_reason"])

    def test_every_branch_is_checked_however_many_there_are(self) -> None:
        for n in range(32):
            self.git(self.repo, "branch", f"old/{n}")
        data = evaluate_gate_all(self.repo)
        self.assertEqual((data["branches_checked"], data["branches_total"]), (32, 32))

    def test_with_very_many_branches_only_the_newest_are_checked_unless_asked(self) -> None:
        for n in range(61):
            self.git(self.repo, "branch", f"old/{n}")
        data = evaluate_gate_all(self.repo)
        self.assertEqual((data["branches_checked"] < 31, data["branches_total"]), (True, 61))
        self.assertEqual(evaluate_gate_all(self.repo, limit=100)["branches_checked"], 61)


if __name__ == "__main__":
    unittest.main()
