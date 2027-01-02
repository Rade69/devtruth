"""`devtruth prove`: run the project's tests at the branch base and at the branch head, then compare per test.

This answers what a trace cannot: did a test really catch the problem (fails at the base, passes at the head),
and did the change break anything that worked (passes at the base, fails at the head).

It EXECUTES the project's test command, so it only runs on an explicit request and the command comes from the
project config (or the CLI), never from the web page. Both states are exported with `git archive` into
temporary folders, so the repository, its index and its worktrees are not touched. Dependency folders are
linked from the real worktree (`prove_link`). There is no sandbox: the code runs on this machine with
the same rights as when you run the tests yourself, and the result says so (`isolated: false`).
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from devtruth.config import load_config
from devtruth.git_truth import detect_default_branch, run_git
from devtruth.test_evidence import changed_test_files, covered_test_files

MAX_TAIL = 3000


def _proof_dir() -> Path:
    override = os.environ.get("DEVTRUTH_PROOF_DIR")
    if override:
        return Path(override)
    base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "devtruth" / "proofs"


def proof_path(repo: Path, head_sha: str) -> Path:
    digest = hashlib.sha256(str(repo.resolve()).encode("utf-8")).hexdigest()[:16]
    return _proof_dir() / digest / f"{head_sha}.json"


def _normalise_id(raw: str, strip: list[str]) -> str:
    """Remove the temporary folder from an id so the same test has the same id at the base and at the head."""
    for s in strip:
        raw = raw.replace(s, "")
    return raw.lstrip("./")


def read_junit_cases(path: Path, strip: list[str] | None = None,
                     failures: list[str] | None = None) -> dict[str, str]:
    """Per-test results from a JUnit XML file: id -> pass | fail | skip.

    `strip` lists temporary folder strings to remove from ids; `failures` collects the first failure messages.
    """
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError):
        return {}
    cases: dict[str, str] = {}
    for case in root.iter("testcase"):
        cid = _normalise_id(f"{case.get('classname') or case.get('file') or ''}::{case.get('name') or ''}", strip or [])
        bad = case.find("failure") if case.find("failure") is not None else case.find("error")
        if bad is not None and failures is not None and len(failures) < 3:
            failures.append(f"{cid}: {(bad.get('message') or bad.text or '').strip()[:300]}")
        if case.find("failure") is not None or case.find("error") is not None:
            status = "fail"
        elif case.find("skipped") is not None:
            status = "skip"
        else:
            status = "pass"
        if cases.get(cid) != "fail":  # a duplicate id keeps the worst result
            cases[cid] = status
    return cases


def compare_cases(base: dict[str, str], head: dict[str, str]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {k: [] for k in
                                 ("fixed", "broken", "still_failing", "new_passing", "new_failing", "removed")}
    for cid, h in head.items():
        b = base.get(cid)
        if b is None:
            if h == "pass":
                out["new_passing"].append(cid)
            elif h == "fail":
                out["new_failing"].append(cid)
        elif b == "fail" and h == "pass":
            out["fixed"].append(cid)
        elif b == "pass" and h == "fail":
            out["broken"].append(cid)
        elif b == "fail" and h == "fail":
            out["still_failing"].append(cid)
    out["removed"] = [cid for cid in base if cid not in head]
    return {k: sorted(v) for k, v in out.items()}


def head_outcome(proof: dict[str, Any]) -> str:
    """`pass`, `fail` or `unknown`. A run that executed no test, or died without a failed test, proves nothing."""
    head = proof["head"]
    if head["failed"] or proof["counts"]["broken"]:
        return "fail"
    if head["exit_code"] == 0 and head["tests"] > head.get("skipped", 0):
        return "pass"
    return "unknown"


def _export(repo: Path, rev: str, dest: Path) -> None:
    """Export the tree of `rev` into `dest` without touching the repository."""
    proc = subprocess.run(["git", "-C", str(repo), "archive", "--format=tar", rev],
                          capture_output=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"git archive {rev[:10]} failed: {proc.stderr.decode(errors='replace')[:200]}")
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as tar:
        tar.extractall(dest, filter="data")


def _overlay_head_tests(repo: Path, base: str, head: str, dest: Path, markers: list[str]) -> list[str]:
    """Copy the test files that the branch added or changed from the head onto the exported base."""
    ok, out, _ = run_git(repo, ["diff", "--name-only", "--diff-filter=AM", base, head])
    copied = []
    for rel in (out.splitlines() if ok else []):
        if not any(m in rel for m in markers):
            continue
        proc = subprocess.run(["git", "-C", str(repo), "show", f"{head}:{rel}"], capture_output=True, check=False)
        if proc.returncode == 0:
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(proc.stdout)
            copied.append(rel)
    return copied


def _link(dest: Path, source_root: Path, names: list[str]) -> tuple[list[str], list[str]]:
    linked, missing = [], []
    for name in names:
        src = source_root / name
        target = dest / name
        if not src.exists():
            missing.append(name)
            continue
        if target.exists() or target.is_symlink():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir() and (src / "composer").is_dir() and (src / "autoload.php").is_file():
            # Composer's autoloader finds the application relative to its own folder, so a symlink would make the
            # copy load the REAL worktree's code. Copy it instead (copy-on-write where the file system allows it).
            try:
                copied = subprocess.run(["cp", "-a", "--reflink=auto", str(src), str(target)],
                                        capture_output=True, check=False).returncode == 0
            except OSError:  # no `cp` on Windows
                copied = False
            if not copied:
                shutil.copytree(src, target, symlinks=True, dirs_exist_ok=True)
        else:
            try:
                target.symlink_to(src.resolve(), target_is_directory=src.is_dir())
            except OSError:  # Windows allows links only with special rights
                if src.is_dir():
                    shutil.copytree(src, target, dirs_exist_ok=True)
                else:
                    shutil.copy2(src, target)
        linked.append(name)
    return linked, missing


def _run(cmd: str, cwd: Path, junit: Path, timeout: int) -> dict[str, Any]:
    started = time.monotonic()
    quoted = subprocess.list2cmdline([str(junit)]) if os.name == "nt" else shlex.quote(str(junit))
    shell_cmd = cmd.replace("{junit}", quoted)
    try:
        proc = subprocess.run(shell_cmd, cwd=str(cwd), shell=True, capture_output=True, text=True,
                              encoding="utf-8", errors="replace",
                              timeout=timeout, check=False, stdin=subprocess.DEVNULL)
        code, out, err = proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        code, out, err = 124, "", f"timed out after {timeout}s"
    except OSError as exc:
        code, out, err = 127, "", f"could not start: {exc}"
    tail = (out + ("\n" + err if err else "")).strip()
    return {"exit_code": code, "seconds": round(time.monotonic() - started, 1), "output_tail": tail[-MAX_TAIL:]}


def prove(repo_path: Path, branch: str, cmd: str | None = None, timeout: int | None = None) -> dict[str, Any]:
    from devtruth.work_items import _detect_base, collect_work_items

    repo = repo_path.resolve()
    cfg = load_config(repo)
    command = cmd or cfg.prove_cmd
    if not command or "{junit}" not in command:
        raise ValueError("Set `prove_cmd` in .devtruth/config.json (or pass --cmd). It must contain {junit}, "
                         "the place where the test command writes its JUnit XML, e.g. "
                         "`php ./vendor/bin/pest --log-junit {junit}`.")
    ok, head, _ = run_git(repo, ["rev-parse", "--verify", f"{branch}^{{commit}}"])
    if not ok:
        raise ValueError(f"Branch `{branch}` does not exist in {repo}.")
    head = head.strip()
    default = cfg.default_branch or detect_default_branch(repo) or "main"
    base_ref, _own, _ahead, base_known = _detect_base(repo, branch, default)
    ok_b, base, _ = run_git(repo, ["merge-base", base_ref, branch])
    if not ok_b or not base.strip():
        raise ValueError(f"Cannot find the base of `{branch}` (compared with `{base_ref}`).")
    base = base.strip()
    if base == head:
        raise ValueError(f"`{branch}` has no commits above its base, nothing to compare.")

    item = collect_work_items(repo, branches=[branch], ignore=[])["items"][0]
    source_root = Path(item["worktree_path"]) if item.get("worktree_path") else repo
    limit = timeout or cfg.prove_timeout
    notes: list[str] = []
    if not base_known:
        notes.append("The branch base is not confirmed by the reflog; the base was taken from "
                     f"`{base_ref}` and may include work that is not the branch's own.")
    if item["git"]["dirty_count"]:
        notes.append(f"{item['git']['dirty_count']} uncommitted files in the worktree were NOT included: only commit "
                     f"{head[:8]} was tested.")

    results: dict[str, Any] = {}
    cases: dict[str, dict[str, str]] = {}
    with tempfile.TemporaryDirectory(prefix="devtruth-prove-") as tmp:
        for label, rev in (("base", base), ("head", head)):
            work = Path(tmp) / "work"  # the same path for both runs, so test ids are identical
            if work.exists():
                shutil.rmtree(work)
            _export(repo, rev, work)
            linked, missing = _link(work, source_root, cfg.prove_link)
            if missing and label == "base":
                notes.append("prove_link entries not found: " + ", ".join(missing))
            if label == "base" and cfg.prove_overlay_tests:
                overlaid = _overlay_head_tests(repo, base, head, work, cfg.test_markers)
                if overlaid:
                    notes.append(f"{len(overlaid)} test file(s) changed by the branch were copied onto the base, so the "
                                 "base is judged by the same tests (new tests cannot exist at the base otherwise).")
            junit = Path(tmp) / f"{label}.junit.xml"
            run = _run(command, work, junit, limit)
            run["linked"] = linked
            fails: list[str] = []
            cases[label] = read_junit_cases(
                junit, strip=[str(work), str(work).strip("/").replace("/", ".")], failures=fails)
            run["failure_samples"] = fails
            run["tests"] = len(cases[label])
            run["failed"] = sum(1 for s in cases[label].values() if s == "fail")
            run["skipped"] = sum(1 for s in cases[label].values() if s == "skip")
            results[label] = run
    results["head"]["changed_tests_covered"] = covered_test_files(
        changed_test_files(item["git"]["files"], cfg.test_markers),
        [cid for cid, s in cases["head"].items() if s != "skip"],
        changed_test_files(run_git(repo, ["ls-tree", "-r", "-z", "--name-only", head])[1].split("\0"), cfg.test_markers))
    if not cases["head"]:
        notes.append("The head run produced no JUnit results; the comparison is empty. Check `prove_cmd` and its output tail.")
    diff = compare_cases(cases["base"], cases["head"])
    proof = {
        "version": 1,
        "config_source": cfg.source,
        "branch": branch,
        "head_sha": head,
        "base_sha": base,
        "base_ref": base_ref,
        "command": command,
        "isolated": False,
        "executed_at": datetime.now(tz=UTC).isoformat(),
        "base": results["base"],
        "head": results["head"],
        "comparison": {k: v[:15] for k, v in diff.items()},
        "counts": {k: len(v) for k, v in diff.items()},
        "notes": notes,
    }
    target = proof_path(repo, head)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(proof, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return proof


def read_proof(repo_path: Path, branch: str) -> dict[str, Any] | None:
    """Latest proof for the CURRENT head of the branch (None if it was not proven at this commit)."""
    ok, head, _ = run_git(repo_path.resolve(), ["rev-parse", "--verify", f"{branch}^{{commit}}"])
    if not ok:
        return None
    target = proof_path(repo_path, head.strip())
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
