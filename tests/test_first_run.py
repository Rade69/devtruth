"""What a person meets when they try the tool for the first time."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests import PYTHON
from devtruth.cli import main
from devtruth.config import ProjectConfig, load_config
from devtruth.git_truth import read_git_state


def _run(*argv: str) -> tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        code = main(list(argv))
    return code, out.getvalue()


class FirstRunTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def _repo(self) -> Path:
        repo = self.tmp / "proj"
        repo.mkdir()
        self._git(repo, "init", "-q", "-b", "main")
        (repo / "a.py").write_text("v = 1\n")
        self._git(repo, "add", "a.py")
        self._git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "Start")
        return repo

    def _git(self, repo: Path, *args: str) -> None:
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)

    def test_folder_without_git_is_an_error_and_not_an_empty_overview(self) -> None:
        plain = self.tmp / "plain"
        plain.mkdir()
        for argv in (["brief"], ["status"], ["gate", "--all"], ["init", "--write"], ["check-report", "x.md"]):
            with self.subTest(argv=argv):
                code, out = _run(*argv, "--repo", str(plain))
                self.assertEqual(code, 2)
                self.assertIn("not a Git repository", out)
        self.assertEqual(list(plain.iterdir()), [])

    def test_config_written_by_init_is_not_an_uncommitted_change(self) -> None:
        repo = self._repo()
        self.assertEqual(_run("init", "--write", "--repo", str(repo))[0], 0)
        self.assertTrue((repo / ".devtruth" / "config.json").is_file())
        self.assertEqual(read_git_state(repo).untracked_files, [])
        (repo / "notes.txt").write_text("x\n")
        self.assertEqual(read_git_state(repo).untracked_files, ["notes.txt"])

    def test_change_of_a_committed_config_is_still_shown(self) -> None:
        repo = self._repo()
        _run("init", "--write", "--repo", str(repo))
        self._git(repo, "add", "-f", ".devtruth/config.json")
        self._git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "Add config")
        (repo / ".devtruth" / "config.json").write_text("{}\n")
        self.assertEqual(read_git_state(repo).changed_files, [".devtruth/config.json"])

    def test_init_before_the_first_report_still_finds_later_ones(self) -> None:
        repo = self._repo()
        _run("init", "--write", "--repo", str(repo))
        cfg = load_config(repo)
        self.assertEqual(cfg.report_globs, ProjectConfig().report_globs)

    def test_subfolder_means_the_whole_project(self) -> None:
        repo = self._repo()
        sub = repo / "src"
        sub.mkdir()
        (repo / "agent_reports").mkdir()
        (repo / "agent_reports" / "x.md").write_text("# x\nChanged `./a.py`.\n")
        self.assertEqual(_run("init", "--write", "--repo", str(sub))[0], 0)
        self.assertTrue((repo / ".devtruth" / "config.json").is_file())
        self.assertFalse((sub / ".devtruth").exists())
        for path in ("agent_reports/x.md", "../agent_reports/x.md"):  # from the root or from where you stand
            with self.subTest(path=path):
                self.assertIn("VERDICT", _run("check-report", path, "--repo", str(sub))[1])
        # the test command still runs in the folder it was asked for
        (sub / "here.txt").write_text("1\n")
        code, out = _run("verify", "--cmd", f'{PYTHON} -c "open(\'here.txt\')"', "--repo", str(sub), "--json")
        stamp = json.loads(out)
        self.assertEqual((code, stamp["passed"], stamp["repo_path"]), (0, True, str(repo.resolve())))


if __name__ == "__main__":
    unittest.main()
