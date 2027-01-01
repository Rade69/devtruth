"""Evidence that tests were really executed, WITHOUT running them again.

Test runners leave traces on disk: JUnit XML files, the Vitest `results.json`, the PHPUnit/Pest result cache,
the pytest cache. This module only reads those files and ties them to the code state: a trace is `FRESH` only
if no file of the worktree changed after it was written (committing the tested code changes nothing); it is
`STALE` if the code changed afterwards; `NONE` if no trace of an executed test exists. It also checks whether the trace mentions the test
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
    ("junit", ".devtruth/junit*.xml"),
    ("junit", "test-results/**/*.xml"),
    ("junit", "build/test-results/**/*.xml"),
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
    failed_cases: list[dict[str, str]] = []
    seen: set[int] = set()
    for suite in suites:
        for case in suite.iter("testcase"):
            if id(case) in seen:
                continue
            seen.add(id(case))
            total += 1
            cfile = (case.get("file") or "").replace("\\", "/")
            cclass = case.get("classname") or ""
            cname = case.get("name") or ""
            if case.find("failure") is not None or case.find("error") is not None:
                failed += 1
                label = f"{cfile}::{cname}" if cfile and cname else (f"{cclass}::{cname}" if cclass and cname else (cname or cfile or cclass or "unknown"))
                failed_cases.append({"label": label, "file": cfile, "classname": cclass, "name": cname})
            if case.find("skipped") is not None:
                skipped += 1
            else:
                names += [cfile, cclass]
    if not total:
        return None
    return {"total": total, "failed": failed, "skipped": skipped, "names": names, "failed_cases": failed_cases}


def _read_vitest(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    results = data.get("results") if isinstance(data, dict) else None
    if not isinstance(results, list):
        return None
    names, failed = [], 0
    failed_cases: list[dict[str, str]] = []
    for entry in results:
        if isinstance(entry, list) and len(entry) == 2 and isinstance(entry[1], dict):
            n = str(entry[0])
            names.append(n)
            if entry[1].get("failed"):
                failed += 1
                failed_cases.append({"label": n, "file": n, "classname": "", "name": n})
    if not names:
        return None
    return {"total": len(names), "failed": failed, "skipped": 0, "names": names, "unit": "test files", "failed_cases": failed_cases}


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
    defect_keys = list(defects) if isinstance(defects, dict) else []
    failed_cases = [{"label": str(k), "file": "", "classname": str(k).split("::", 1)[0], "name": str(k)} for k in defect_keys]
    return {"total": len(times), "failed": len(defect_keys), "skipped": 0, "names": list(times), "failed_cases": failed_cases}


def _read_pytest(path: Path) -> dict[str, Any] | None:
    try:
        failed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(failed, dict):
        return None
    total = 0
    names = list(failed)
    failed_cases = [
        {"label": str(k), "file": str(k).split("::", 1)[0], "classname": "", "name": str(k)}
        for k in failed
    ]
    nodeids = path.parent / "nodeids"
    try:
        ids = json.loads(nodeids.read_text(encoding="utf-8"))
        if isinstance(ids, list):
            total = len(ids)
            names += [str(i) for i in ids]
    except (OSError, json.JSONDecodeError):
        pass
    return {"total": total, "failed": len(failed), "skipped": 0, "names": names,
            "unknown_total": total == 0, "failed_cases": failed_cases}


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


def _changed_at(path: Path) -> float | None:
    """When the file last changed on disk. ctime also catches an edit that restores an old modification time
    (not on Windows, where it is the creation time)."""
    try:
        st = path.lstat()
    except OSError:
        return None
    return max(st.st_mtime, st.st_ctime)


def _removed_at(root: Path, rel: str) -> float:
    """Latest possible time `rel` was deleted: the last change of its nearest folder that still exists."""
    folder = (root / rel).parent
    while folder != root and not folder.is_dir():
        folder = folder.parent
    try:
        return folder.stat().st_mtime
    except OSError:
        return float("inf")


def _listed_files(worktree: Path, *what: str) -> list[str] | None:
    ok, out, _ = run_git(worktree, ["ls-files", "-z", *what], exact_names=True)
    return [rel for rel in out.split("\0") if rel] if ok else None


def _submodules(worktree: Path) -> list[Path]:
    """Checked out submodules, nested ones included. Git lists them as one entry, so their files need a separate look."""
    found = []
    for line in _listed_files(worktree, "--stage") or []:
        meta, _, rel = line.partition("\t")
        if meta.startswith("160000 ") and (worktree / rel / ".git").exists():
            found += [worktree / rel, *_submodules(worktree / rel)]
    return found


def _last_change_time(worktree: Path, traces: set[Path]) -> float:
    """Last change of any tracked or untracked (not ignored) file, from the disk and not from commit dates."""
    files = _listed_files(worktree, "--cached", "--others", "--exclude-standard")
    if files is None:
        return float("inf")  # unknown must not look fresh
    latest = 0.0
    for rel in files:
        path = worktree / rel
        if path in traces:
            continue
        changed = _changed_at(path)
        latest = max(latest, _removed_at(worktree, rel) if changed is None else changed)
    return latest


def _head_when(worktree: Path, written: float) -> str | None:
    """The commit HEAD was at when the trace was written, from the reflog. None if the reflog cannot tell.

    The reflog counts whole seconds, so this looks one second further back. An entry older than the one before it
    has a made-up date and is treated as newer than the trace.
    """
    ok, out, _ = run_git(worktree, ["reflog", "show", "--date=unix", "--format=%H %gd", "HEAD"])
    entries = re.findall(r"^([0-9a-f]+) HEAD@\{(\d+)\}$", out, re.MULTILINE) if ok else []
    if not entries or int(entries[-1][1]) > written:
        return None
    sha, newest = entries[-1][0], int(entries[-1][1])
    for entry_sha, when in reversed(entries):
        if int(when) < newest or int(when) > written - 1:
            break
        sha, newest = entry_sha, int(when)
    return sha


def _deleted_after(worktree: Path, written: float) -> bool:
    """True if a commit made after `written` removed a file that was still there when the trace was written."""
    then = _head_when(worktree, written)
    if then is None:
        return True  # a commit date can be set to anything, so nothing else can rule out a deletion
    ok, deleted, _ = run_git(worktree, ["diff", "--name-only", "-z", "--no-renames", "--diff-filter=D", then, "HEAD"],
                             exact_names=True)
    return not ok or any(not (worktree / rel).exists() and _removed_at(worktree, rel) > written
                         for rel in deleted.split("\0") if rel)


_RENAME_BRACES_RE = re.compile(r"\{[^{}]* => ([^{}]*)\}")
_TEST_FILE_RE = re.compile(r"^(?:test_.+|.+[_.-](?:test|spec)|.+(?:Test|Tests|Spec))\.[A-Za-z]+$")


_JS_TESTS_RE = re.compile(r"(?:^|/)__tests__/(?:.+/)?[^/]+(?<!\.d)\.[cm]?[jt]sx?$")


def changed_test_files(files: list[str], markers: list[str]) -> list[str]:
    """Changed files matching `test_markers` that a runner would list as tests (not helpers or fixtures). Resolves `a/{old => new}/b`."""
    resolved = [_RENAME_BRACES_RE.sub(r"\1", f).replace("//", "/").rsplit(" => ", 1)[-1] for f in files]
    return [f for f in resolved
            if any(m in f for m in markers) and (_TEST_FILE_RE.match(Path(f).name) or _JS_TESTS_RE.search(f))]


def _match_strength(file: str, ident: str, unique: bool) -> tuple[bool, int, bool] | None:
    """How closely one identifier of an executed test (`tests/a/FooTest.php`, `tests.a.test_foo`) points to `file`.

    Folders are compared from the file name outwards; a different folder means another file with the same name.
    The exception is a PHP class name, whose namespace need not follow the folders, when the project has only
    one such file. A path (with `/` or the file extension) is always taken at its word.
    """
    path = Path(file)
    folders = [p.casefold() for p in re.split(r"[./\\]+", str(path.parent)) if p]
    best = None
    for m in re.finditer(rf"(?<!\w){re.escape(path.stem)}(?!\w)", ident):
        before = re.sub(r"^[^/\\]*:", "", ident[:m.start()])  # Vitest writes `project:path`
        if before and before[-1] not in "./\\":
            continue
        named = [p.casefold() for p in re.split(r"[./\\]+", before) if p]
        has_suffix = re.match(rf"{re.escape(path.suffix)}(?!\w)", ident[m.end():]) is not None
        shared = min(len(named), len(folders))
        if named[len(named) - shared:] != folders[len(folders) - shared:]:
            if not (unique and path.suffix == ".php" and not has_suffix and "/" not in before):
                continue
            shared = 0
        strength = (has_suffix, shared, len(named) == len(folders))
        best = max(best, strength) if best else strength
    return best


def covered_test_files(test_files: list[str], executed: list[str], all_tests: list[str]) -> list[str]:
    """Those of `test_files` that the names of executed tests point to.

    `all_tests` are the test files of the project: a name that fits several of them equally well covers none.
    """
    idents = {entry.split("::", 1)[0] for entry in executed} - {""}  # after `::` comes the name of a case
    by_word: dict[str, list[str]] = {}
    for ident in idents:
        for word in set(re.findall(r"\w+", ident)):
            by_word.setdefault(word, []).append(ident)
    by_stem: dict[str, set[str]] = {}
    for f in [*all_tests, *test_files]:
        by_stem.setdefault(Path(f).stem, set()).add(f)
    covered = []
    for file in test_files:
        stem = Path(file).stem
        rivals = by_stem[stem] - {file}
        candidates = min((by_word.get(w, []) for w in re.findall(r"\w+", stem)), key=len, default=idents)
        for ident in candidates:
            own = _match_strength(file, ident, not rivals)
            if own and all((_match_strength(r, ident, False) or (False, -1, False)) < own for r in rivals):
                covered.append(file)
                break
    return covered


def _case_is_known(case: dict[str, str], patterns: list[str]) -> bool:
    if not patterns:
        return False
    cfile = case.get("file", "")
    cclass = case.get("classname", "")
    cname = case.get("name", "")
    label = case.get("label", "")
    candidates = [c for c in (label, cfile, cclass, cname, f"{cclass}::{cname}" if cclass and cname else "") if c]
    if cclass and "." in cclass and not cfile:
        candidates.append(cclass.replace(".", "/"))
    for pat in patterns:
        p = pat.replace("\\", "/")
        for cand in candidates:
            if cand == p or fnmatch.fnmatchcase(cand, p):
                return True
            # Allow pattern without leading path (e.g. `Authorization/FooTest.php`) or partial `fnmatch`
            if "/" in p and cand.endswith(p):
                return True
    return False


def collect_test_evidence(
    worktree: Path | None,
    branch: str,
    changed_files: list[str],
    test_markers: list[str],
    extra_globs: list[str] | None = None,
    known_failures: list[str] | None = None,
) -> dict[str, Any]:
    """Look for traces of executed tests in the branch's worktree and judge their freshness."""
    if worktree is None or not worktree.is_dir():
        return {
            "changed_tests_missing": changed_test_files(changed_files, test_markers),
            "level": "NONE",
            "reason": "The branch has no worktree, so no test traces can be read.",
            "sources": [],
            "known_failed": 0,
            "new_failed": 0,
            "known_failures": [],
            "new_failures": [],
        }
    known_pats = known_failures or []
    sources_spec = list(_DEFAULT_SOURCES) + [("junit", g) for g in (extra_globs or [])]
    found = [(kind, path) for kind, pattern in sources_spec for path in _find_files(worktree, pattern)]
    changed_tests = [f for f in changed_test_files(changed_files, test_markers) if "\ufffd" in f or (worktree / f).exists()]
    roots = [worktree, *_submodules(worktree)] if found else []
    last_change = max((_last_change_time(root, {path for _, path in found}) for root in roots), default=0.0)
    all_tests = changed_test_files(_listed_files(worktree) or [], test_markers) if found and changed_tests else []
    covered_fresh: set[str] = set()
    now = time.time()
    seen: set[Path] = set()
    sources: list[dict[str, Any]] = []
    for kind, path in found:
        if path in seen:
            continue
        seen.add(path)
        info = _READERS[kind](path)
        if info is None:
            continue
        mtime = path.stat().st_mtime
        is_fresh = mtime >= last_change and not any(_deleted_after(root, mtime) for root in roots)
        covered = covered_test_files(changed_tests, info["names"], all_tests)
        if is_fresh:
            covered_fresh.update(covered)
        known_list: list[str] = []
        new_list: list[str] = []
        for fc in info.get("failed_cases") or []:
            if _case_is_known(fc, known_pats):
                known_list.append(fc["label"])
            else:
                new_list.append(fc["label"])
        untracked_fails = max(0, info["failed"] - (len(known_list) + len(new_list)))
        sources.append({
            "kind": kind,
            "path": path.relative_to(worktree).as_posix(),
            "age_seconds": max(0, int(now - mtime)),
            "after_last_change": is_fresh,
            "total": info["total"],
            "failed": info["failed"],
            "known_failed": len(known_list),
            "new_failed": len(new_list) + untracked_fails,
            "known_failures": known_list[:50],
            "new_failures": new_list[:50],
            "skipped": info.get("skipped", 0),
            "unit": info.get("unit", "tests"),
            "unknown_total": bool(info.get("unknown_total")),
            "changed_tests_covered": len(covered),
            "changed_tests_total": len(changed_tests),
            "_mtime": mtime,
        })
    if not sources:
        return {
            "level": "NONE",
            "sources": [],
            "changed_tests_missing": changed_tests,
            "reason": "No trace of an executed test run was found (JUnit XML, Vitest, PHPUnit/Pest or pytest cache).",
            "known_failed": 0,
            "new_failed": 0,
            "known_failures": [],
            "new_failures": [],
        }
    sources.sort(key=lambda s: -s["_mtime"])
    for s in sources:
        s.pop("_mtime")
    fresh = [s for s in sources if s["after_last_change"]]
    if fresh and all(s["total"] <= s["skipped"] and not s["failed"] for s in fresh):
        return {
            "level": "NONE",
            "reason": "The trace lists no executed test (all skipped, or the number is unknown).",
            "sources": sources[:5],
            "known_failed": 0,
            "new_failed": 0,
            "known_failures": [],
            "new_failures": [],
            "changed_tests_missing": changed_tests,
        }
    pool = fresh or sources
    top = pool[0]
    new_failed_total = max(s["new_failed"] for s in pool)
    known_failed_total = top["known_failed"]
    if fresh:
        if new_failed_total:
            level = "FRESH_FAIL"
            reason = (
                f"A test run wrote its results after the last change of the branch "
                f"({known_failed_total} known, {new_failed_total} new failure(s))."
                if known_failed_total
                else "A test run wrote its results after the last change of the branch."
            )
        else:
            level = "FRESH_PASS"
            reason = (
                f"A test run wrote its results after the last change of the branch "
                f"({known_failed_total} known failure(s), 0 new)."
                if known_failed_total
                else "A test run wrote its results after the last change of the branch."
            )
    else:
        level = "STALE"
        reason = ("Test results exist, but the code changed after they were written, or the reflog no longer "
                  "reaches back far enough to tell.")
    return {
        "level": level,
        "reason": reason,
        "sources": sources[:5],
        "known_failed": known_failed_total,
        "new_failed": new_failed_total,
        "known_failures": top["known_failures"],
        "new_failures": top["new_failures"],
        "changed_tests_missing": [t for t in changed_tests if t not in covered_fresh],
    }


# ---------------------------------------------------------------------------------------------
# Claims about tests inside an agent's report, compared with the traces above.
# ---------------------------------------------------------------------------------------------

_PASS_CLAIM_RES = [
    re.compile(r"\ball\s+(?:the\s+)?tests?\s+(?:pass(?:ed|ing)?|are\s+green|green)\b", re.IGNORECASE),
    re.compile(r"\btests?\s+(?:pass(?:ed|ing)?|are\s+green)\b", re.IGNORECASE),
    re.compile(r"\b\d+\s+(?:tests?\s+)?pass(?:ed|ing)\b", re.IGNORECASE),
]
_COUNT_RE = re.compile(r"\b(\d+)\s+(?:tests?\s+)?pass(?:ed|ing)\b", re.IGNORECASE)
_FAIL_COUNT_RE = re.compile(r"\b(\d+)\s+(?:tests?\s+)?fail(?:ed|ing|ures?)\b", re.IGNORECASE)
# "no failures" confirms a claim, so it must not be read as a negation of it.
_NO_PROBLEMS_RE = re.compile(
    r"\bno\s+(?:\w+\s+)?(?:fail(?:ures?|ed|ing)|errors?|regressions?|warnings?|issues?|problems?|skip(?:s|ped))\b"
    r"(?!\s+tests?\s+(?:\w+\s+)?(?:pass|green))",  # "no failing tests pass" really is a negation
    re.IGNORECASE)


def extract_test_claims(text: str, extra_patterns: list[str] | None = None) -> dict[str, Any]:
    """Find statements like "all tests pass" / "12 passed" in a report. Purely textual, no judgement yet."""
    patterns = _PASS_CLAIM_RES + [re.compile(p, re.IGNORECASE) for p in (extra_patterns or [])]
    # Ignore negations on the same line, e.g. "tests did not pass" / "not all tests pass".
    pass_lines = []
    for line in text.splitlines():
        negated = re.search(r"\b(not|n't|never|no)\b", _NO_PROBLEMS_RE.sub(" ", line), re.IGNORECASE)
        if any(p.search(line) for p in patterns) and not negated:
            pass_lines.append(line.strip()[:160])
    counts = [int(m.group(1)) for m in _COUNT_RE.finditer(text)]
    failed_counts = [int(m.group(1)) for m in _FAIL_COUNT_RE.finditer(text)]
    return {
        "claims_pass": bool(pass_lines),
        "example": pass_lines[0] if pass_lines else None,
        "passed_counts": counts[:5],
        "failed_counts": failed_counts[:5],
    }


def judge_test_claims(claims: dict[str, Any] | None, evidence: dict[str, Any]) -> dict[str, Any]:
    """Compare what the report says about tests with what the traces show."""
    if not claims or not (claims.get("claims_pass") or claims.get("passed_counts")):
        return {"verdict": "NO_CLAIM", "detail": "The report makes no claim that tests passed."}
    level = evidence.get("level", "NONE")
    sources = evidence.get("sources") or []
    top = sources[0] if sources else None
    if level == "FRESH_FAIL" and top:
        new_f = evidence.get("new_failed", top["failed"])
        known_f = evidence.get("known_failed", 0)
        extra = f" ({known_f} known, {new_f} new)" if known_f else ""
        return {"verdict": "CONTRADICTED",
                "detail": f"The report says tests passed, but the latest trace shows {top['failed']} failed{extra} "
                          f"({top['path']}), written after the last change."}
    if level == "FRESH_PASS" and top:
        known_f = evidence.get("known_failed", 0)
        mismatch = [n for n in claims.get("passed_counts", [])
                    if top["unit"] == "tests" and not top["unknown_total"] and n != top["total"]]
        if mismatch and top["total"] not in claims.get("passed_counts", []):
            return {"verdict": "COUNT_DIFFERS",
                    "detail": f"The report says {mismatch[0]} tests passed; the trace has {top['total']} "
                              f"({top['path']}). A partial run may explain it."}
        note = f" ({known_f} known failure(s), 0 new)" if known_f else ""
        return {"verdict": "SUPPORTED", "detail": f"The claim is consistent with the fresh trace {top['path']}{note}."}
    if level == "STALE":
        return {"verdict": "STALE_EVIDENCE",
                "detail": "The report says tests passed, but the code changed after the only trace was written."}
    return {"verdict": "UNPROVEN",
            "detail": "The report says tests passed, but no trace of an executed test confirms it."}
