"""Linked worktrees inherit `.devtruth/config.json` from the main worktree, without sharing traces or stamps."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from devtruth.cli import main as cli_main
from devtruth.config import load_config
from devtruth.evidence import build_evidence
from devtruth.gate import evaluate_gate, evaluate_gate_all
from devtruth.report_audit import audit_report
from devtruth.review_brief import build_review_brief
from devtruth.verify_stamp import run_verify_and_stamp
from devtruth.work_items import collect_work_items

BRANCH = "radovan/login-form"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout.strip()


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _commit(cwd: Path, subject: str) -> str:
    _git(cwd, "add", "-A")
    _git(cwd, "commit", "-qm", subject)
    return _git(cwd, "rev-parse", "--short=9", "HEAD")


def _run_cli(*args: str, env: dict[str, str] | None = None) -> tuple[int, str, str]:
    import io
    from contextlib import redirect_stderr, redirect_stdout

    out, err = io.StringIO(), io.StringIO()
    with mock.patch.dict(os.environ, env or {}, clear=False):
        with redirect_stdout(out), redirect_stderr(err):
            code = cli_main(list(args))
    return code, out.getvalue(), err.getvalue()


class ConfigFromMainWorktreeTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.main = self.tmp / "repo"
        self.wt = self.tmp / "wt"
        self.stamp_dir = self.tmp / "stamps"
        self.main.mkdir()
        _git(self.main, "init", "-q", "-b", "main")
        _write(self.main, "src/app.py", "v = 1\n")
        _commit(self.main, "Initial commit")
        _git(self.main, "worktree", "add", "-q", str(self.wt), "-b", BRANCH)
        self.env_patch = mock.patch.dict(
            os.environ,
            {"DEVTRUTH_STAMP_DIR": str(self.stamp_dir)},
            clear=False,
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        # Ensure DEVTRUTH_CONFIG is not leaking from the outer environment
        os.environ.pop("DEVTRUTH_CONFIG", None)

    def _main_cfg(self, data: dict) -> Path:
        return _write(self.main, ".devtruth/config.json", json.dumps(data, indent=2))

    def _junit(self, root: Path, failed: bool = False, name: str = "test_known", file_path: str = "tests/test_app.py") -> Path:
        fail_el = '<failure message="known boom">err</failure>' if failed else ""
        xml = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<testsuite name="pytest" tests="1" failures="' + ("1" if failed else "0") + '">'
            f'<testcase classname="tests.test_app" file="{file_path}" name="{name}" time="0.01">{fail_el}</testcase>'
            "</testsuite>\n"
        )
        return _write(root, ".devtruth/junit.xml", xml)

    def test_linked_worktree_inherits_config_from_main_worktree(self) -> None:
        cfg_path = self._main_cfg({
            "default_branch": "main",
            "known_failures": ["tests/test_app.py::test_known"],
            "task_globs": ["docs/tasks/*.md"],
            "report_globs": ["docs/reports/**/*.md"],
        })
        cfg = load_config(self.wt)
        self.assertEqual(cfg.source, str(cfg_path))
        self.assertEqual(cfg.known_failures, ["tests/test_app.py::test_known"])
        self.assertEqual(cfg.task_globs, ["docs/tasks/*.md"])
        self.assertEqual(cfg.report_globs, ["docs/reports/**/*.md"])

    def test_worktree_own_config_wins_over_main_worktree(self) -> None:
        self._main_cfg({"known_failures": ["from_main"]})
        wt_cfg = _write(self.wt, ".devtruth/config.json", json.dumps({"known_failures": ["from_wt"]}))
        cfg = load_config(self.wt)
        self.assertEqual(cfg.source, str(wt_cfg))
        self.assertEqual(cfg.known_failures, ["from_wt"])

    def test_env_override_wins_over_worktree_and_main(self) -> None:
        self._main_cfg({"known_failures": ["from_main"]})
        _write(self.wt, ".devtruth/config.json", json.dumps({"known_failures": ["from_wt"]}))
        env_cfg = _write(self.tmp, "override.json", json.dumps({"known_failures": ["from_env"]}))
        with mock.patch.dict(os.environ, {"DEVTRUTH_CONFIG": str(env_cfg)}):
            cfg = load_config(self.wt)
        self.assertEqual(cfg.source, str(env_cfg))
        self.assertEqual(cfg.known_failures, ["from_env"])

        missing = self.tmp / "does-not-exist.json"
        with mock.patch.dict(os.environ, {"DEVTRUTH_CONFIG": str(missing)}):
            cfg_missing = load_config(self.wt)
        self.assertEqual(cfg_missing.source, "default")
        self.assertEqual(cfg_missing.known_failures, [])

    def test_no_config_anywhere_reports_none_in_text_and_json(self) -> None:
        self.assertEqual(load_config(self.wt).source, "default")
        code, out_txt, _ = _run_cli("gate", BRANCH, "--repo", str(self.wt))
        self.assertIn(code, (0, 1, 2))
        self.assertIn("Config: none (using defaults)", out_txt)
        _, out_json, _ = _run_cli("gate", BRANCH, "--repo", str(self.wt), "--json")
        payload = json.loads(out_json)
        self.assertEqual(payload["config_source"], "default")

    def test_inherited_config_resolves_relative_globs_and_known_failures_in_gate(self) -> None:
        cfg_path = self._main_cfg({
            "default_branch": "main",
            "task_globs": ["docs/tasks/*.md"],
            "report_globs": ["docs/reports/**/*.md"],
            "task_key_pattern": r"\b(T-\d+[A-Z]?)\b",
            "known_failures": ["tests/test_app.py::test_known"],
        })
        _write(self.wt, "src/app.py", "v = 2\n")
        _write(self.wt, "docs/tasks/T-12C-login.md", f"# T-12C Login\nBranch `{BRANCH}`.\n")
        sha = _commit(self.wt, "Implement T-12C")
        _write(
            self.wt,
            "docs/reports/T-12C-impl.md",
            f"---\nagent: pi-1\n---\n# T-12C impl\nBranch `{BRANCH}`. Commit `{sha}` changed `src/app.py`.\n",
        )
        _commit(self.wt, "Add T-12C report")
        self._junit(self.wt, failed=True, name="test_known", file_path="tests/test_app.py")

        wt_gate = evaluate_gate(self.wt, BRANCH)
        main_gate = evaluate_gate(self.main, BRANCH)

        self.assertEqual(wt_gate["config_source"], str(cfg_path))
        self.assertEqual(main_gate["config_source"], str(cfg_path))
        self.assertEqual(wt_gate["task_key"], "T-12C")
        self.assertEqual(wt_gate["verdict"], main_gate["verdict"])
        self.assertEqual(wt_gate["verdict"], "READY_WITH_NOTES")

        wt_tests = next(c for c in wt_gate["checks"] if c["name"] == "tests")
        wt_report = next(c for c in wt_gate["checks"] if c["name"] == "report")
        self.assertEqual(wt_tests["status"], "warn", wt_tests)
        self.assertIn("1 known failure(s), 0 new", wt_tests["detail"])
        self.assertIn(wt_report["status"], ("pass", "warn"), wt_report)
        self.assertNotIn("no implementation report", wt_report["detail"].lower())

    def test_main_worktree_trace_and_verify_stamp_never_count_for_worktree(self) -> None:
        self._main_cfg({"default_branch": "main"})
        _write(self.wt, "src/app.py", "v = 2\n")
        _commit(self.wt, "Change in worktree")
        # Put a fresh passing trace AND a fresh verify stamp in the MAIN checkout only
        self._junit(self.main, failed=False)
        stamp = run_verify_and_stamp(self.main, command=f'"{sys.executable}" -c "print(123)"')
        self.assertTrue(stamp["passed"])

        item = collect_work_items(self.wt, branches=[BRANCH], ignore=[])["items"][0]
        self.assertEqual(item["verify"]["freshness"], "UNVERIFIED")
        self.assertEqual(item["test_evidence"]["level"], "NONE")

        gate = evaluate_gate(self.wt, BRANCH)
        tests_check = next(c for c in gate["checks"] if c["name"] == "tests")
        self.assertEqual(tests_check["status"], "warn", tests_check)
        self.assertIn("no test trace or verify stamp", tests_check["detail"])

    def test_all_config_loading_commands_report_config_source(self) -> None:
        cfg_path = self._main_cfg({
            "default_branch": "main",
            "report_globs": ["docs/reports/**/*.md"],
            "task_globs": ["docs/tasks/*.md"],
        })
        _write(self.wt, "src/app.py", "v = 2\n")
        sha = _commit(self.wt, "Change app")
        report_rel = "docs/reports/T-10-impl.md"
        _write(self.wt, report_rel, f"---\nagent: pi-1\n---\n# T-10 impl\nBranch `{BRANCH}`. Commit `{sha}` changed `src/app.py`.\n")
        _commit(self.wt, "Add report")

        cfg_line = f"Config: {cfg_path}"

        # brief
        _, out, _ = _run_cli("brief", "--repo", str(self.wt))
        self.assertIn(cfg_line, out)
        _, out_j, _ = _run_cli("brief", "--repo", str(self.wt), "--json")
        self.assertEqual(json.loads(out_j)["config_source"], str(cfg_path))

        # gate
        _, out, _ = _run_cli("gate", BRANCH, "--repo", str(self.wt))
        self.assertIn(cfg_line, out)
        _, out_j, _ = _run_cli("gate", BRANCH, "--repo", str(self.wt), "--json")
        self.assertEqual(json.loads(out_j)["config_source"], str(cfg_path))

        # gate --all
        _, out, _ = _run_cli("gate", "--all", "--repo", str(self.wt))
        self.assertIn(cfg_line, out)
        _, out_j, _ = _run_cli("gate", "--all", "--repo", str(self.wt), "--json")
        self.assertEqual(json.loads(out_j)["config_source"], str(cfg_path))

        # check-report
        _, out, _ = _run_cli("check-report", report_rel, "--repo", str(self.wt))
        self.assertIn(cfg_line, out)
        _, out_j, _ = _run_cli("check-report", report_rel, "--repo", str(self.wt), "--json")
        self.assertEqual(json.loads(out_j)["config_source"], str(cfg_path))

        # evidence
        self.assertIn(cfg_line, build_evidence(self.wt, BRANCH))

        # review-brief
        self.assertIn(cfg_line, build_review_brief(self.wt, BRANCH))

        # prove
        proof_dir = self.tmp / "proofs"
        script = (
            "import sys; from pathlib import Path; "
            "p = Path(sys.argv[1]); "
            "p.write_text('<testsuite tests=\"1\" failures=\"0\"><testcase name=\"t\"/></testsuite>')"
        )
        cmd = f'"{sys.executable}" -c \'{script}\' {{junit}}'
        with mock.patch.dict(os.environ, {"DEVTRUTH_PROOF_DIR": str(proof_dir)}):
            _, out_j, _ = _run_cli("prove", BRANCH, "--repo", str(self.wt), "--cmd", cmd, "--yes", "--json")
            self.assertEqual(json.loads(out_j)["config_source"], str(cfg_path))
            _, out_t, _ = _run_cli("prove", BRANCH, "--repo", str(self.wt), "--cmd", cmd, "--yes")
            self.assertIn(cfg_line, out_t)

        # summarize --dry-run
        _, out, _ = _run_cli("summarize", BRANCH, "--model", "claude", "--repo", str(self.wt), "--dry-run")
        self.assertIn(cfg_line, out)

        # Direct API checks
        self.assertEqual(collect_work_items(self.wt, branches=[BRANCH], ignore=[])["config_source"], str(cfg_path))
        self.assertEqual(evaluate_gate_all(self.wt)["config_source"], str(cfg_path))
        self.assertEqual(audit_report(self.wt, Path(report_rel), branch=BRANCH)["config_source"], str(cfg_path))

    def test_invalid_inherited_config_raises_with_main_path(self) -> None:
        cfg_path = _write(self.main, ".devtruth/config.json", '{"unknown_field": 1}')
        with self.assertRaises(ValueError) as ctx:
            load_config(self.wt)
        self.assertIn(str(cfg_path), str(ctx.exception))

    def test_linked_worktree_subdir_via_cli_inherits_main_config(self) -> None:
        cfg_path = self._main_cfg({
            "default_branch": "main",
            "known_failures": ["tests/test_app.py::test_known"],
        })
        nested = self.wt / "sub" / "dir"
        nested.mkdir(parents=True)
        _, out_txt, _ = _run_cli("gate", BRANCH, "--repo", str(nested))
        self.assertIn(f"Config: {cfg_path}", out_txt)
        _, out_json, _ = _run_cli("gate", BRANCH, "--repo", str(nested), "--json")
        self.assertEqual(json.loads(out_json)["config_source"], str(cfg_path))

    def test_bare_repo_does_not_read_config_outside_repo(self) -> None:
        bare_parent = self.tmp / "bare-parent"
        bare_parent.mkdir()
        bare_repo = bare_parent / "proj.git"
        bare_wt = bare_parent / "wt"
        _git(bare_parent, "init", "-q", "--bare", str(bare_repo))
        # Seed commit into the bare repo from a temp clone
        seed = self.tmp / "seed"
        _git(self.tmp, "clone", "-q", str(bare_repo), str(seed))
        _write(seed, "f.txt", "1\n")
        _commit(seed, "init")
        _git(seed, "push", "-q", "origin", "HEAD:refs/heads/main")
        _git(bare_repo, "worktree", "add", "-q", str(bare_wt), "main")
        # Stray config sitting next to proj.git must NOT be picked up
        _write(bare_parent, ".devtruth/config.json", json.dumps({"known_failures": ["should_not_load"]}))
        cfg = load_config(bare_wt)
        self.assertEqual(cfg.source, "default")
        self.assertEqual(cfg.known_failures, [])

    def test_untracked_task_and_report_in_main_worktree_give_same_gate_from_both_folders(self) -> None:
        cfg_path = self._main_cfg({
            "default_branch": "main",
            "task_globs": ["docs/agent-tasks/*.md"],
            "report_globs": ["agent_reports/**/*.md"],
            "task_key_pattern": r"\b(T-\d+[A-Z]?)\b",
        })
        _write(self.wt, "src/app.py", "v = 2\n")
        sha = _commit(self.wt, "Implement catalog lookup")
        # Untracked task and report ONLY in the main checkout (report links via task key, no Branch: header)
        _write(
            self.main,
            "docs/agent-tasks/T-12c-login.md",
            f"# T-12c Login\nTASK-ONLY-IN-MAIN\nBranch: `{BRANCH}`\n",
        )
        _write(
            self.main,
            "agent_reports/2000-01-01_T-12c.md",
            f"---\nagent: pi-2\ntasks:\n  - T-12c\nwork_status: completed\n---\n"
            f"# T-12c impl\nREPORT-ONLY-IN-MAIN\nCommit `{sha}` changed `src/app.py`.\n",
        )
        # Put a passing trace in the main checkout only: must NOT count as proof for the worktree
        self._junit(self.main, failed=False)

        wt_gate = evaluate_gate(self.wt, BRANCH)
        main_gate = evaluate_gate(self.main, BRANCH)

        self.assertEqual(wt_gate["config_source"], str(cfg_path))
        self.assertEqual(wt_gate["task_key"], "T-12C")
        self.assertEqual(main_gate["task_key"], "T-12C")
        self.assertEqual(wt_gate["verdict"], main_gate["verdict"])

        wt_report = next(c for c in wt_gate["checks"] if c["name"] == "report")
        main_report = next(c for c in main_gate["checks"] if c["name"] == "report")
        self.assertEqual(wt_report["status"], main_report["status"])
        self.assertNotIn("no implementation report", wt_report["detail"].lower())

        # Trace from the main checkout must still NOT count as proof for the worktree
        wt_tests = next(c for c in wt_gate["checks"] if c["name"] == "tests")
        self.assertEqual(wt_tests["status"], "warn", wt_tests)
        self.assertIn("no test trace or verify stamp", wt_tests["detail"])

        # Task key resolution works from the linked worktree too
        wt_gate_by_key = evaluate_gate(self.wt, "T-12C")
        self.assertEqual(wt_gate_by_key["branch"], BRANCH)

        # Evidence and review-brief read the task/report content from the main worktree
        packet = build_evidence(self.wt, BRANCH)
        self.assertIn("TASK-ONLY-IN-MAIN", packet)
        self.assertIn("REPORT-ONLY-IN-MAIN", packet)
        brief = build_review_brief(self.wt, BRANCH)
        self.assertIn("[T-12C]", brief)
        self.assertIn("agent_reports/2000-01-01_T-12c.md", brief)

    def test_worktree_task_and_report_win_over_main_worktree(self) -> None:
        self._main_cfg({
            "default_branch": "main",
            "task_globs": ["docs/agent-tasks/*.md"],
            "report_globs": ["agent_reports/**/*.md"],
        })
        _write(self.wt, "src/app.py", "v = 2\n")
        sha = _commit(self.wt, "Change app")
        _write(self.main, "docs/agent-tasks/T-9-task.md", f"# T-9 MAIN-TASK\nBranch: `{BRANCH}`\n")
        _write(self.wt, "docs/agent-tasks/T-9-task.md", f"# T-9 WT-TASK\nBranch: `{BRANCH}`\n")
        _write(
            self.main,
            "agent_reports/T-9-impl.md",
            f"---\nagent: pi-1\n---\n# T-9 MAIN-REPORT\nBranch: `{BRANCH}`\nCommit `{sha}` changed `src/app.py`.\n",
        )
        _write(
            self.wt,
            "agent_reports/T-9-impl.md",
            f"---\nagent: pi-1\n---\n# T-9 WT-REPORT\nBranch: `{BRANCH}`\nCommit `{sha}` changed `src/app.py`.\n",
        )

        packet = build_evidence(self.wt, BRANCH)
        self.assertIn("WT-TASK", packet)
        self.assertIn("WT-REPORT", packet)
        self.assertNotIn("MAIN-TASK", packet)
        self.assertNotIn("MAIN-REPORT", packet)

    def test_own_worktree_config_does_not_inherit_main_tasks_or_reports(self) -> None:
        self._main_cfg({
            "default_branch": "main",
            "task_globs": ["docs/agent-tasks/*.md"],
            "report_globs": ["agent_reports/**/*.md"],
        })
        _write(self.wt, ".devtruth/config.json", json.dumps({
            "default_branch": "main",
            "task_globs": ["docs/agent-tasks/*.md"],
            "report_globs": ["agent_reports/**/*.md"],
        }))
        _write(self.wt, "src/app.py", "v = 2\n")
        sha = _commit(self.wt, "Change app")
        _write(self.main, "docs/agent-tasks/T-99-task.md", f"# T-99 main only\nBranch: `{BRANCH}`\n")
        _write(
            self.main,
            "agent_reports/T-99-impl.md",
            f"---\nagent: pi-1\ntasks:\n  - T-99\n---\n# T-99 main report\nCommit `{sha}` changed `src/app.py`.\n",
        )
        item = collect_work_items(self.wt, branches=[BRANCH], ignore=[])["items"][0]
        self.assertIsNone(item["task_file"])
        self.assertIsNone(item["report"])


if __name__ == "__main__":
    unittest.main()
