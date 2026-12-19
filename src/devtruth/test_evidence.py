"""Evidence that tests were really executed, WITHOUT running them again.

Test runners leave traces on disk: JUnit XML files, the Vitest `results.json`, the PHPUnit/Pest result cache,
the pytest cache. This module only reads those files and ties them to the code state: a trace is `FRESH` only
if it was written after the last change of the branch (latest commit and any dirty file); it is `STALE` if
the code changed afterwards; `NONE` if no trace exists. It also checks whether the trace mentions the test
files that the branch changed.

Honest limit: a file's modification time can be faked. This is evidence that a runner wrote results,
not a cryptographic proof; for that, use `devtruth verify` (which runs the command itself).
"""

from __future__ import annotations

import fnmatch
import json
import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from devtruth.git_truth import run_git

# (kind, glob relative to the worktree)
_DEFAULT_SOURCES: list[tuple[str, str]] = [
    ("junit", "junit*.xml"),
    ("junit", "test-results/**/*.xml"),
    ("junit", "build/test-results/**/*.xml"),
    ("junit", "agent_reports/**/junit*.xml"),
    ("vitest", "node_modules/.vite/vitest/**/results.json"),
    ("phpunit", ".phpunit.result.cache"),
    ("phpunit", ".phpunit.cache/test-results"),
    ("phpunit", "storage/framework/testing/*.result.cache"),
    ("pytest", ".pytest_cache/v/cache/lastfailed"),
]
_SKIP_DIRS = {".git", "vendor", ".venv", "venv", "__pycache__"}


def _read_junit(path: Path) -> dict[str, Any] | None:
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError):
        return None
    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
    if not suites:
        return None
    total = failed = skipped = 0
    names: list[str] = []
    seen: set[int] = set()
    for suite in suites:
        for case in suite.iter("testcase"):
            if id(case) in seen:
                continue
            seen.add(id(case))
            total += 1
            if case.find("failure") is not None or case.find("error") is not None:
                failed += 1
            if case.find("skipped") is not None:
                skipped += 1
            names.append(f"{case.get('file', '')} {case.get('classname', '')}")
    if not total:
        return None
    return {"total": total, "failed": failed, "skipped": skipped, "names": names}


def _read_vitest(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    results = data.get("results") if isinstance(data, dict) else None
    if not isinstance(results, list):
        return None
    names, failed = [], 0
    for entry in results:
        if isinstance(entry, list) and len(entry) == 2 and isinstance(entry[1], dict):
            names.append(str(entry[0]))
            failed += 1 if entry[1].get("failed") else 0
    if not names:
        return None
    return {"total": len(names), "failed": failed, "skipped": 0, "names": names, "unit": "test files"}


def _read_phpunit(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    times = data.get("times") or {}
    defects = data.get("defects") or {}
    if not isinstance(times, dict) or not times:
        return None
    return {"total": len(times), "failed": len(defects) if isinstance(defects, dict) else 0,
            "skipped": 0, "names": list(times)}


def _read_pytest(path: Path) -> dict[str, Any] | None:
    try:
        failed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(failed, dict):
        return None
    total = 0
    names = list(failed)
    nodeids = path.parent / "nodeids"
    try:
        ids = json.loads(nodeids.read_text(encoding="utf-8"))
        if isinstance(ids, list):
            total = len(ids)
            names += [str(i) for i in ids]
    except (OSError, json.JSONDecodeError):
        pass
    return {"total": total, "failed": len(failed), "skipped": 0, "names": names,
            "unknown_total": total == 0}


_READERS = {"junit": _read_junit, "vitest": _read_vitest, "phpunit": _read_phpunit, "pytest": _read_pytest}


def _find_files(root: Path, pattern: str) -> list[Path]:
    found = []
    try:
        for p in root.glob(pattern):
            if p.is_file() and not (_SKIP_DIRS & set(p.relative_to(root).parts[:-1]) - {"node_modules"}):
                found.append(p)
    except (OSError, ValueError):
        return []
    return found


def _last_change_time(repo: Path, branch: str, dirty: list[str]) -> float:
    ok, out, _ = run_git(repo, ["log", "-1", "--format=%ct", branch])
    latest = float(out.strip()) if ok and out.strip().isdigit() else 0.0
    for rel in dirty:
        try:
            latest = max(latest, (repo / rel).stat().st_mtime)
        except OSError:
            continue
    return latest


def collect_test_evidence(
    worktree: Path | None,
    branch: str,
    changed_files: list[str],
    dirty_files: list[str],
    test_markers: list[str],
    extra_globs: list[str] | None = None,
) -> dict[str, Any]:
    """Look for traces of executed tests in the branch's worktree and judge their freshness."""
    if worktree is None or not worktree.is_dir():
        return {"level": "NONE", "reason": "The branch has no worktree, so no test traces can be read.", "sources": []}
    sources_spec = list(_DEFAULT_SOURCES) + [("junit", g) for g in (extra_globs or [])]
    last_change = _last_change_time(worktree, branch, dirty_files)
    changed_tests = [f for f in changed_files if any(m in f for m in test_markers)]
    now = time.time()
    seen: set[Path] = set()
    sources: list[dict[str, Any]] = []
    for kind, pattern in sources_spec:
        for path in _find_files(worktree, pattern):
            if path in seen:
                continue
            seen.add(path)
            info = _READERS[kind](path)
            if info is None:
                continue
            mtime = path.stat().st_mtime
            haystack = " ".join(info["names"])
            covered = [t for t in changed_tests if Path(t).stem in haystack or t in haystack]
            sources.append({
                "kind": kind,
                "path": str(path.relative_to(worktree)),
                "age_seconds": max(0, int(now - mtime)),
                "after_last_change": mtime >= last_change,
                "total": info["total"],
                "failed": info["failed"],
                "skipped": info.get("skipped", 0),
                "unit": info.get("unit", "tests"),
                "unknown_total": bool(info.get("unknown_total")),
                "changed_tests_covered": len(covered),
                "changed_tests_total": len(changed_tests),
                "_mtime": mtime,
            })
    if not sources:
        return {"level": "NONE", "sources": [],
                "reason": "No trace of an executed test run was found (JUnit XML, Vitest, PHPUnit/Pest or pytest cache)."}
    sources.sort(key=lambda s: -s["_mtime"])
    for s in sources:
        s.pop("_mtime")
    fresh = [s for s in sources if s["after_last_change"]]
    pool = fresh or sources
    failed = [s for s in pool if s["failed"]]
    if fresh:
        level = "FRESH_FAIL" if failed else "FRESH_PASS"
        reason = "A test run wrote its results after the last change of the branch."
    else:
        level = "STALE"
        reason = "Test results exist, but the code changed after they were written."
    return {"level": level, "reason": reason, "sources": sources[:5]}
