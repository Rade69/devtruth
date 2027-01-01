"""The main branch has nothing to hand over, and "N of M files" never has an M smaller than N."""

from __future__ import annotations

import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from devtruth.evidence import build_evidence
from devtruth.gate import evaluate_gate_all
from devtruth.work_items import collect_work_items


class Repo(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.git("init", "-q", "-b", "main")
        self.git("commit", "-qm", "Start", "--allow-empty")

    def git(self, *args: str) -> str:
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=self.repo, check=True,
                              capture_output=True, text=True, encoding="utf-8").stdout.strip()

    def write(self, rel: str, text: str) -> None:
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


class MainBranchTests(Repo):
    def test_gate_all_does_not_list_the_main_branch(self) -> None:
        self.assertEqual(evaluate_gate_all(self.repo)["rows"], [])

    def test_not_even_with_a_report_and_uncommitted_work(self) -> None:
        self.write("agent_reports/main.md", "# notes\nBranch `main`.\n")
        self.assertEqual(evaluate_gate_all(self.repo)["rows"], [])


class MergedBranchCountTests(Repo):
    def test_the_total_is_the_number_of_files_that_were_compared(self) -> None:
        self.git("switch", "-qc", "feature/done")
        for name in ("a", "b", "c", "d"):
            self.write(f"src/{name}.py", "x = 1\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "Add files")
        sha = self.git("rev-parse", "--short=9", "HEAD")
        self.git("switch", "-q", "main")
        self.git("merge", "-q", "--ff-only", "feature/done")
        self.write("agent_reports/done.md", f"# done\nBranch `feature/done`. Commit `{sha}`. Changed `src/a.py`.\n")
        item = collect_work_items(self.repo, branches=["feature/done"], ignore=[])["items"][0]
        text = item["developer_summary"] + build_evidence(self.repo, "feature/done")
        counts = [(int(n), int(m)) for n, m in re.findall(r"does not mention (\d+) of (\d+)", text)]
        self.assertEqual(counts, [(3, 4), (3, 4)], text)


if __name__ == "__main__":
    unittest.main()
