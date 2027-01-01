"""Regression tests: an unknown or missing result must never be shown as a passed one, nor a clean one as broken."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import PYTHON, SUCCEED
from devtruth.cli import _print_gate_all, main
from devtruth.diff_rules import scan_diff_rules
from devtruth.gate import evaluate_gate, evaluate_gate_all
from devtruth.prove import _link, prove
from devtruth.test_evidence import covered_test_files, extract_test_claims
from devtruth.verify_stamp import run_verify_and_stamp
from devtruth.work_items import collect_work_items

BRANCH = "feature/thing"
PASSED = '<testsuite><testcase classname="tests.test_other" name="test_x"/></testsuite>'
SKIPPED = '<testsuite><testcase classname="tests.test_other" name="test_x"><skipped/></testcase></testsuite>'


class FalseVerdictTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        env = mock.patch.dict(os.environ, {
            "DEVTRUTH_PROOF_DIR": str(self.tmp / "proofs"), "DEVTRUTH_STAMP_DIR": str(self.tmp / "stamps")})
        env.start()
        self.addCleanup(env.stop)

    def git(self, *args: str, when: float | None = None) -> str:
        env = dict(os.environ)
        if when is not None:
            env["GIT_COMMITTER_DATE"] = env["GIT_AUTHOR_DATE"] = f"{int(when)} +0000"
        return subprocess.run(["git", *args], cwd=self.repo, env=env, capture_output=True, text=True, encoding="utf-8",
                              check=True).stdout.strip()

    def write(self, rel: str, text: str) -> Path:
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def start(self, files: dict[str, str] | None = None, **config: object) -> None:
        self.git("init", "-b", "main")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "user.name", "Test User")
        self.write(".gitignore", ".devtruth/\nagent_reports/\n")
        self.write("src/app.py", "v = 1\n")
        for rel, text in (files or {}).items():
            self.write(rel, text)
        self.write(".devtruth/config.json", json.dumps({"default_branch": "main", **config}))
        self.commit("Start")
        self.git("switch", "-c", BRANCH)

    def commit(self, subject: str, when: float | None = None) -> None:
        self.git("add", "-A")
        self.git("commit", "-m", subject, when=when)

    def report(self, text: str = "") -> None:
        sha = self.git("rev-parse", "--short=9", "HEAD")
        files = " ".join(f"`{f}`" for f in self.git("diff", "--name-only", "main...HEAD").splitlines())
        self.write("agent_reports/thing.md",
                   f"---\nagent: pi-1\nwork_status: completed\n---\n# thing\nBranch `{BRANCH}`. Commit `{sha}` changed {files}.\n{text}\n")

    def trace(self, xml: str = PASSED) -> Path:
        return self.write(".devtruth/junit.xml", xml)

    def item(self) -> dict:
        return collect_work_items(self.repo, branches=[BRANCH], ignore=[])["items"][0]

    def check(self, name: str) -> dict:
        return next(c for c in evaluate_gate(self.repo, BRANCH)["checks"] if c["name"] == name)

    # 1. prove -------------------------------------------------------------------------------

    def _prove(self, script: str) -> dict:
        self.start({"run.py": script}, prove_cmd=PYTHON + " run.py {junit}")
        self.write("src/app.py", "v = 2\n")
        self.commit("Change app")
        self.report("All tests pass.")
        return prove(self.repo, BRANCH)

    def test_prove_without_results_is_not_a_pass(self) -> None:
        self._prove("import sys\nsys.exit(1)\n")
        item = self.item()
        self.assertEqual(item["test_evidence"]["level"], "NONE")
        self.assertEqual(item["test_claim_check"]["verdict"], "UNPROVEN")
        self.assertIn("no usable result", item["developer_summary"])
        self.assertEqual(evaluate_gate(self.repo, BRANCH)["verdict"], "READY_WITH_NOTES")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(["prove", BRANCH, "--yes", "--repo", str(self.repo)]), 1)
        self.assertIn("this is not a pass", out.getvalue())

    def test_prove_that_crashes_after_some_passing_tests_is_not_a_pass(self) -> None:
        self._prove(f"import sys, pathlib\npathlib.Path(sys.argv[1]).write_text({PASSED!r})\nsys.exit(255)\n")
        self.assertEqual(self.item()["test_evidence"]["level"], "NONE")

    def test_prove_with_passing_tests_is_still_a_pass(self) -> None:
        self._prove(f"import sys, pathlib\npathlib.Path(sys.argv[1]).write_text({PASSED!r})\n")
        self.assertEqual(self.item()["test_evidence"]["level"], "FRESH_PASS")
        self.assertEqual(evaluate_gate(self.repo, BRANCH)["verdict"], "READY")

    # 2. diff rules --------------------------------------------------------------------------

    def test_diff_rules_see_lines_added_to_a_renamed_file(self) -> None:
        self.start({"src/old.py": "".join(f"line{i} = 1\n" for i in range(60)) + "cmd = 'git reset --hard'\n"})
        self.git("mv", "src/old.py", "src/new.py")
        with (self.repo / "src/new.py").open("a") as fh:
            fh.write("run('git push --force')\n")
        self.commit("Move module")
        self.report()
        found = self.item()["diff_findings"]
        self.assertEqual([(f["file"], f["line"]) for f in found], [("src/new.py", 62)])  # old lines are not "added"
        self.assertEqual(self.check("diff_rules")["status"], "fail")

    def test_diff_rules_see_a_file_renamed_to_a_secret_path(self) -> None:
        self.start({"settings.txt": "A=1\nB=2\n"})
        self.git("mv", "settings.txt", ".env")
        self.commit("Move settings")
        self.report()
        self.assertEqual([f["file"] for f in self.item()["diff_findings"]], [".env"])

    # 3. executed tests ----------------------------------------------------------------------

    def test_trace_with_only_skipped_tests_is_not_a_pass(self) -> None:
        self.start()
        self.write("src/app.py", "v = 2\n")
        self.commit("Change app")
        self.report("All tests pass.")
        self.trace(SKIPPED)
        item = self.item()
        self.assertEqual(item["test_evidence"]["level"], "NONE")
        self.assertEqual(item["test_claim_check"]["verdict"], "UNPROVEN")
        self.assertEqual(self.check("tests")["status"], "warn")

    def test_gate_wants_the_changed_tests_to_have_run(self) -> None:
        self.start()
        self.write("tests/test_new.py", "def test_n(): pass\n")
        self.write("tests/helper.py", "x = 1\n")  # not a test file, no runner ever lists it
        self.commit("Add new test")
        self.report()
        self.trace()
        check = self.check("tests")
        self.assertEqual(check["status"], "warn")
        self.assertIn("tests/test_new.py", check["detail"])
        self.assertNotIn("helper.py", check["detail"])
        skipped_new = '<testcase classname="tests.test_new" name="test_n"><skipped/></testcase></testsuite>'
        self.trace(PASSED.replace("</testsuite>", skipped_new))
        self.assertEqual(self.check("tests")["status"], "warn")
        self.trace(PASSED.replace("test_other", "test_new_helpers"))  # a longer name is another file
        self.assertEqual(self.check("tests")["status"], "warn")
        self.trace(PASSED.replace("test_other", "test_new"))
        self.assertEqual(self.check("tests")["status"], "pass")

    def test_deleted_test_file_does_not_have_to_run(self) -> None:
        self.start({"tests/test_gone.py": "def test_g(): pass\n"})
        self.git("rm", "-q", "tests/test_gone.py")
        self.commit("Remove obsolete test")
        self.report()
        self.trace()
        self.assertEqual(self.check("tests")["status"], "pass")

    # 4. transferred -------------------------------------------------------------------------

    def test_transferred_branch_with_uncommitted_work_is_not_finished(self) -> None:
        self.start()
        self.write("src/app.py", "v = 2\n")
        self.commit("Change app")
        self.report()
        sha = self.git("rev-parse", "HEAD")
        self.git("switch", "main")
        self.write("other.txt", "1\n")
        self.commit("Advance main")
        self.git("cherry-pick", sha)
        self.git("switch", BRANCH)
        self.assertEqual(evaluate_gate(self.repo, BRANCH)["verdict"], "TRANSFERRED")
        self.write("src/unsaved.py", "important = True\n")
        gate = evaluate_gate(self.repo, BRANCH)
        self.assertEqual((gate["verdict"], gate["exit_code"]), ("PARTIALLY_TRANSFERRED", 1))
        self.assertEqual(gate["primary_reason"], "dirty")
        self.assertIn("src/unsaved.py", next(c for c in gate["checks"] if c["name"] == "worktree")["detail"])
        self.assertEqual(self.item()["state"], "NEEDS_ATTENTION")
        self.assertEqual([r["branch"] for r in evaluate_gate_all(self.repo)["rows"]], [BRANCH])
        shown = collect_work_items(self.repo, hide_transferred=True)["items"]
        self.assertIn(BRANCH, [i["branch"] for i in shown])

    # 5. review ------------------------------------------------------------------------------

    def test_review_without_an_author_is_not_independent(self) -> None:
        self.start(risk_paths=["src/*"])
        self.write("src/app.py", "v = 2\n")
        self.commit("Change app")
        self.report()
        self.trace()
        sha = self.git("rev-parse", "--short=9", "HEAD")
        body = f"# thing review\nBranch `{BRANCH}`. Commit `{sha}`.\n"
        self.write("agent_reports/thing-review.md", body)
        check = self.check("review")
        self.assertEqual(check["status"], "fail")
        self.assertIn("thing-review.md", check["detail"])
        self.write("agent_reports/thing-review.md", f"---\nagent: pi-2\nreport_type: review\n---\n{body}")
        self.assertEqual(self.check("review")["status"], "pass")

    def test_review_without_an_author_counts_when_independence_is_not_required(self) -> None:
        self.start(risk_paths=["src/*"], review_independent=False)
        self.write("src/app.py", "v = 2\n")
        self.commit("Change app")
        self.report()
        sha = self.git("rev-parse", "--short=9", "HEAD")
        self.write("agent_reports/thing-review.md", f"# thing review\nBranch `{BRANCH}`. Commit `{sha}`.\n")
        self.assertEqual(self.check("review")["status"], "pass")

    # 6. freshness ---------------------------------------------------------------------------

    def _level(self) -> str:
        return self.item()["test_evidence"]["level"]

    def test_committing_the_tested_code_keeps_the_trace_fresh(self) -> None:
        self.start({"src/gone.py": "x = 1\n"})
        self.write("src/app.py", "v = 2\n")
        self.git("rm", "-q", "src/gone.py")
        self.trace()
        self.commit("Change app", when=time.time() + 60)
        self.assertEqual(self._level(), "FRESH_PASS")

    def test_changes_after_the_trace_still_make_it_stale(self) -> None:
        past = time.time() - 3600

        def edit() -> None:
            self.write("src/app.py", "v = 3\n")

        def edit_with_old_mtime() -> None:
            os.utime(self.write("src/app.py", "v = 3\n"), (past, past))

        def delete() -> None:
            (self.repo / "src/gone.py").unlink()

        def many_untracked() -> None:
            for i in range(12):
                self.write(f"src/u{i:02}.py", "1\n")

        changes = [edit, edit_with_old_mtime, delete, many_untracked]
        if os.name == "nt":  # Python cannot see there that the modification time was set back
            changes.remove(edit_with_old_mtime)
        for change in changes:
            for committed in (False, True):
                with self.subTest(change=change.__name__, committed=committed):
                    self.repo = self.tmp / f"{change.__name__}-{committed}"
                    self.repo.mkdir()
                    self.start({"src/gone.py": "x = 1\n"})
                    self.write("src/app.py", "v = 2\n")
                    self.commit("Change app")
                    self.trace()
                    self.assertEqual(self._level(), "FRESH_PASS")
                    time.sleep(0.02)
                    change()
                    if committed:
                        self.commit("Change again")
                    self.assertEqual(self._level(), "STALE")

    # 7. owned keys --------------------------------------------------------------------------

    def test_keys_added_on_the_base_are_not_reported_as_removed(self) -> None:
        self.start({"lang/en.json": '{\n"a": "1",\n"b": "2"\n}'}, owned_key_files=["lang/*.json"], owned_key_severity="block")
        self.write("lang/en.json", '{\n"mine": "1",\n"a": "1",\n"b": "2"\n}')
        self.commit("Add key")
        self.report()
        self.git("switch", "main")
        self.write("lang/en.json", '{\n"a": "1",\n"b": "changed",\n"other": "1"\n}')
        self.commit("Add other key")
        self.git("switch", BRANCH)
        self.assertEqual(self.item()["owned_key_findings"], [])
        self.write("lang/en.json", '{\n"mine": "1",\n"b": "2"\n}')
        self.commit("Drop key")
        self.assertEqual([f["keys"] for f in self.item()["owned_key_findings"]], [["a"]])

    # Claims and coverage of the overview ----------------------------------------------------

    def test_no_failures_is_part_of_the_claim_and_not_a_negation(self) -> None:
        for text, expected in (
            ("All tests pass, no failures.", True),
            ("All tests passed with no new errors", True),
            ("Tests pass, no regressions", True),
            ("No tests pass", False),
            ("Not all tests pass, no errors in the log", False),
            ("Tests never passed", False),
        ):
            with self.subTest(text=text):
                self.assertEqual(extract_test_claims(text)["claims_pass"], expected)

    def test_gate_all_says_how_many_branches_it_did_not_check(self) -> None:
        self.start()
        for name in ("b1", "b2", "local-x"):
            self.git("branch", name)
        self.write(".devtruth/ignore", "local-*\n")
        payload = evaluate_gate_all(self.repo, limit=2)
        self.assertEqual((payload["branches_checked"], payload["branches_total"]), (2, 3))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            _print_gate_all(payload)
        self.assertIn("2 most recent of 3 branches", out.getvalue())
        with contextlib.redirect_stdout(io.StringIO()) as out:
            _print_gate_all(evaluate_gate_all(self.repo))
        self.assertNotIn("most recent of", out.getvalue())

    # Findings of the independent review -----------------------------------------------------

    def _rules(self) -> list[tuple[str, str]]:
        rules = [{"id": "line", "pattern": "DANGER", "severity": "block", "message": "m"},
                 {"id": "path", "pattern": r"(^|/)secret\.txt$", "target": "path", "severity": "block", "message": "m"},
                 {"id": "in-b", "pattern": "RISK", "paths": ["b/*"], "severity": "block", "message": "m"}]
        return [(f["id"], f["file"]) for f in scan_diff_rules(self.repo, "main", BRANCH, rules)]

    def test_verify_stamp_does_not_prove_that_a_changed_test_ran(self) -> None:
        self.start()
        self.write("src/app.py", "v = 2\n")
        self.commit("Change app")
        self.report()
        run_verify_and_stamp(self.repo, SUCCEED)
        self.assertEqual(self.check("tests")["status"], "pass")
        self.write("tests/test_new.py", "def test_n(): pass\n")
        self.commit("Add test")
        self.report()
        run_verify_and_stamp(self.repo, SUCCEED)
        check = self.check("tests")
        self.assertEqual(check["status"], "warn")
        self.assertIn("tests/test_new.py", check["detail"])

    def test_review_is_not_independent_when_the_implementer_is_unknown(self) -> None:
        for required, status in ((True, "fail"), (False, "pass")):
            with self.subTest(review_independent=required):
                self.repo = self.tmp / f"impl-{required}"
                self.repo.mkdir()
                self.start(risk_paths=["src/*"], review_independent=required)
                self.write("src/app.py", "v = 2\n")
                self.commit("Change app")
                self.report()
                report = self.repo / "agent_reports/thing.md"
                report.write_text(report.read_text().replace("agent: pi-1\n", ""))
                sha = self.git("rev-parse", "--short=9", "HEAD")
                self.write("agent_reports/thing-review.md",
                           f"---\nagent: pi-1\nreport_type: review\n---\n# thing review\nBranch `{BRANCH}`. Commit `{sha}`.\n")
                check = self.check("review")
                self.assertEqual(check["status"], status)
                self.assertNotIn("independent review present", check["detail"])

    def test_tests_with_the_same_name_are_told_apart_by_folder(self) -> None:
        both = ["tests/a/test_user.py", "tests/b/test_user.py"]
        for executed, files, expected in (
            (["tests.a.test_user.Case"], both, both[:1]),
            (["/tmp/work/tests/b/test_user.py"], both, both[1:]),
            (["test_user"], both, []),  # could be either of them
            (["test_user"], both[:1], both[:1]),
            (["Tests\\\\Feature\\\\FooTest"], ["tests/Feature/FooTest.php", "tests/Unit/FooTest.php"], ["tests/Feature/FooTest.php"]),
            (["tests/FooTest.php::it works"], ["tests/FooTest.php", "pkg/tests/FooTest.php"], ["tests/FooTest.php"]),
            (["com.example.FooTest"], ["src/test/java/com/example/FooTest.java"], ["src/test/java/com/example/FooTest.java"]),
            (["two words/test_x.py"], ["two words/test_x.py"], ["two words/test_x.py"]),
            (["pkg/two words/test_x.py::test_a"], ["two words/test_x.py", "pkg/two words/test_x.py"], ["pkg/two words/test_x.py"]),
            (["P\\Spec\\FooTest"], ["tests/Feature/FooTest.php"], ["tests/Feature/FooTest.php"]),  # the only FooTest there is
            (["P\\Spec\\FooTest"], ["tests/Feature/FooTest.php", "tests/Unit/FooTest.php"], []),
            (["tests/b/test_user.py::test_ok"], both[:1], []),  # names another file, although it is the only test_user
            (["tests.b.test_user"], both[:1], []),
            (["tests/Unit/FooTest.php"], ["tests/Feature/FooTest.php"], []),
            (["tests/test_other.py::reads test_user"], both[:1], []),  # only mentioned in the name of another test
            (["src/a.test.ts"], ["src/a.test.ts", "src/a.test.tsx"], ["src/a.test.ts"]),
        ):
            with self.subTest(executed=executed):
                self.assertEqual(covered_test_files(files, executed, files), expected)

    def test_unchanged_test_of_the_same_name_does_not_cover_the_changed_one(self) -> None:
        self.start({"tests/a/test_user.py": "1\n", "tests/b/test_user.py": "1\n"})
        self.write("tests/b/test_user.py", "2\n")
        self.commit("Change test")
        self.report()
        self.trace(PASSED.replace("tests.test_other", "tests.a.test_user"))
        self.assertEqual(self.check("tests")["status"], "warn")
        self.trace(PASSED.replace("tests.test_other", "tests.b.test_user"))
        self.assertEqual(self.check("tests")["status"], "pass")

    def test_js_tests_folder_is_recognised(self) -> None:
        self.start()
        self.write("src/__tests__/foo.js", "1\n")
        self.write("src/__tests__/data.json", "{}\n")
        self.commit("Add js test")
        self.report()
        self.trace()
        self.assertEqual(self.item()["test_evidence"]["changed_tests_missing"], ["src/__tests__/foo.js"])

    def test_personal_git_settings_do_not_change_the_diff_rules(self) -> None:
        self.start({"old.py": "DANGER\n" + "x\n" * 40})
        self.git("mv", "old.py", "new.py")
        self.write("b/risk.py", "RISK\n")
        self.commit("Move and add")
        expected = [("in-b", "b/risk.py")]
        self.assertEqual(self._rules(), expected)
        marker = self.tmp / "ran"
        script = self.tmp / "ext.sh"
        script.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
        script.chmod(0o755)
        for key, value in (("diff.external", str(script)), ("diff.renames", "false"), ("diff.noprefix", "true"),
                           ("diff.mnemonicPrefix", "true"), ("color.ui", "always")):
            with self.subTest(setting=key):
                self.git("config", key, value)
                self.assertEqual(self._rules(), expected)
                self.git("config", "--unset", key)
        self.assertFalse(marker.exists())

    def test_diff_rules_read_unusual_file_names(self) -> None:
        self.start({"plain.txt": "a\nb\nc\n"})
        names = ["ž/secret.txt", "two words/secret.txt"]
        if os.name != "nt":  # Windows does not allow quotes in file names
            names.append('quo"te/secret.txt')
        for name in names:
            self.write(name, "1\n")
        self.git("mv", "plain.txt", "č-secret.txt")
        (self.repo / "đ").mkdir()
        self.git("mv", "č-secret.txt", "đ/secret.txt")
        self.commit("Add files")
        self.report()
        self.assertEqual(sorted(f for _, f in self._rules()), sorted([*names, "đ/secret.txt"]))
        self.assertIn("ž/secret.txt", self.item()["git"]["files"])

    def test_no_failing_tests_pass_is_not_a_claim(self) -> None:
        for text, expected in (("no failing tests pass", False), ("No failed tests are green", False),
                               ("All tests pass, no failing tests", True), ("All tests pass, no failed tests left", True)):
            with self.subTest(text=text):
                self.assertEqual(extract_test_claims(text)["claims_pass"], expected)

    def test_deleted_file_is_noticed_without_a_usable_reflog(self) -> None:
        for case in ("expired", "old commit date", "expired, old commit date"):
            with self.subTest(case=case):
                self.repo = self.tmp / case.replace(" ", "-").replace(",", "")
                self.repo.mkdir()
                self.start({"src/gone.py": "1\n"})
                self.write("src/app.py", "v = 2\n")
                self.commit("Change app")
                self.trace()
                self.assertEqual(self._level(), "FRESH_PASS")
                time.sleep(0.02)
                self.git("rm", "-q", "src/gone.py")
                self.git("commit", "-m", "Remove", when=978307200 if "old" in case else None)
                if "expired" in case:
                    self.git("reflog", "expire", "--expire=now", "--all")
                self.assertEqual(self._level(), "STALE")

    def test_change_inside_a_submodule_makes_the_trace_stale(self) -> None:
        main_repo = self.repo
        self.repo = self.tmp / "lib"
        self.repo.mkdir()
        self.start({"lib.py": "1\n", "gone.py": "1\n"})
        self.repo = main_repo
        self.start()
        self.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(self.tmp / "lib"), "vendorlib")
        self.commit("Add library")
        self.trace()
        self.assertEqual(self._level(), "FRESH_PASS")
        time.sleep(0.02)
        self.write("vendorlib/lib.py", "2\n")
        self.assertEqual(self._level(), "STALE")
        self.trace()
        self.assertEqual(self._level(), "FRESH_PASS")
        time.sleep(0.02)
        (self.repo / "vendorlib/gone.py").unlink()
        self.assertEqual(self._level(), "STALE")

    def test_matching_many_tests_is_fast(self) -> None:
        files = [f"tests/a/test_{i}.py" for i in range(1000)]
        started = time.monotonic()
        self.assertEqual(covered_test_files(files, [f"tests.a.test_{i}.Case" for i in range(1000)], files), files)
        self.assertLess(time.monotonic() - started, 2)

    def test_change_in_a_file_with_an_undecodable_name_is_noticed(self) -> None:
        self.start()
        path = os.fsencode(self.repo) + b"/src/bad-\xff.py"
        try:
            with open(path, "w") as fh:
                fh.write("1\n")
        except (OSError, UnicodeError):
            self.skipTest("the file system does not allow such a name")
        self.commit("Add file")
        self.trace()
        self.assertEqual(self._level(), "FRESH_PASS")
        time.sleep(0.02)
        with open(path, "w") as fh:
            fh.write("2\n")
        self.assertEqual(self._level(), "STALE")
        run_verify_and_stamp(self.repo, SUCCEED)
        with open(path, "w") as fh:
            fh.write("3\n")
        self.assertNotEqual(self.item()["verify"]["freshness"], "FRESH_PASS")

    def test_own_review_counts_when_independence_is_not_required(self) -> None:
        for required, status in ((True, "fail"), (False, "pass")):
            with self.subTest(review_independent=required):
                self.repo = self.tmp / f"own-{required}"
                self.repo.mkdir()
                self.start(risk_paths=["src/*"], review_independent=required)
                self.write("src/app.py", "v = 2\n")
                self.commit("Change app")
                self.report()
                sha = self.git("rev-parse", "--short=9", "HEAD")
                self.write("agent_reports/thing-review.md",
                           f"---\nagent: pi-1\nreport_type: review\n---\n# thing review\nBranch `{BRANCH}`. Commit `{sha}`.\n")
                check = self.check("review")
                self.assertEqual(check["status"], status)
                self.assertNotIn("independent review present", check["detail"])

    def test_missing_trace_of_a_changed_test_is_not_called_a_test_that_did_not_run(self) -> None:
        self.start()
        self.write("src/__tests__/helper.js", "1\n")
        self.commit("Add helper")
        self.report()
        self.trace()
        self.assertIn("no trace shows", self.check("tests")["detail"])

    def test_dependencies_are_copied_where_links_are_not_allowed(self) -> None:
        self.start({"node_modules/a/index.js": "1\n"})
        dest = self.tmp / "copy"
        with mock.patch.object(Path, "symlink_to", side_effect=OSError("not permitted")):
            self.assertEqual(_link(dest, self.repo, ["node_modules", "none"]), (["node_modules"], ["none"]))
        self.assertFalse((dest / "node_modules").is_symlink())
        self.assertTrue((dest / "node_modules/a/index.js").is_file())


if __name__ == "__main__":
    unittest.main()
