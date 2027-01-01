"""A file whose only difference is CRLF vs LF is listed apart and is not counted as uncommitted work."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from devtruth.gate import evaluate_gate
from devtruth.git_truth import compute_working_tree_fingerprint, read_git_state
from devtruth.work_items import collect_work_items

BRANCH = "feature/thing"


class LineEndingChangeTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.git("init", "-q", "-b", "main")
        self.git("config", "core.autocrlf", "false")
        self.write("a.py", b"x = 1\ny = 2\n")
        self.write("b.py", b"z = 3\n")
        self.git("add", "a.py", "b.py")
        self.git("commit", "-qm", "Start")
        self.git("switch", "-qc", BRANCH)
        self.write("c.py", b"w = 4\n")
        self.git("add", "c.py")
        self.git("commit", "-qm", "Add c")
        self.write("a.py", b"x = 1\r\ny = 2\r\n")

    def git(self, *args: str) -> str:
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=self.repo, check=True,
                              capture_output=True, text=True, encoding="utf-8").stdout.strip()

    def write(self, rel: str, data: bytes) -> None:
        (self.repo / rel).write_bytes(data)

    def test_line_endings_alone_are_not_uncommitted_work(self) -> None:
        state = read_git_state(self.repo)
        self.assertEqual((state.changed_files, state.eol_only_files, state.is_dirty), ([], ["a.py"], False))
        item = collect_work_items(self.repo, branches=[BRANCH], ignore=[])["items"][0]
        self.assertEqual((item["git"]["dirty_count"], item["git"]["eol_only_count"]), (0, 1))

    def test_gate_mentions_them(self) -> None:
        checks = {c["name"]: c for c in evaluate_gate(self.repo, BRANCH)["checks"]}
        self.assertEqual(checks["worktree"]["status"], "pass")
        self.assertEqual(checks["line_endings"]["status"], "warn")

    def test_a_real_edit_still_counts(self) -> None:
        self.write("b.py", b"z = 30\r\n")
        state = read_git_state(self.repo)
        self.assertEqual((state.changed_files, state.eol_only_files), (["b.py"], ["a.py"]))

    def test_a_staged_edit_counts_even_when_the_file_was_put_back(self) -> None:
        self.write("b.py", b"z = 30\n")
        self.git("add", "b.py")
        self.write("b.py", b"z = 3\r\n")
        self.assertEqual(read_git_state(self.repo).changed_files, ["b.py"])

    def test_verify_fingerprint_still_sees_a_line_ending_change(self) -> None:
        before = compute_working_tree_fingerprint(self.repo, read_git_state(self.repo))
        self.write("a.py", b"x = 1\r\ny = 2\n")
        self.assertNotEqual(before, compute_working_tree_fingerprint(self.repo, read_git_state(self.repo)))


if __name__ == "__main__":
    unittest.main()
