"""Mechanical check of an agent's Markdown report against the real Git state.

Does not require special YAML front matter or any wrapper: it works on any
Markdown report (Claude Code, Codex, pi, OpenCode or a human write-up).

Principle: the report is only a `CLAIM`. This module extracts the commit hashes and
file paths mentioned in the text and checks them exclusively against Git and the file system.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from devtruth.git_truth import read_git_state, run_git

_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_HEX_COLOR_RE = re.compile(r"#[0-9a-f]{6}\b", re.IGNORECASE)
_COMMIT_TOKEN_RE = re.compile(r"(?<![0-9a-fA-F/_-])([0-9a-f]{7,40})(?![0-9a-fA-F/_-])")

# A file path with at least one `/` and a known extension (npr. src/app.py, resources/js/App.vue)
_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])"
    r"((?:\./)?[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)"
    r"(?:#L\d+(?:-L\d+)?|:\d+)?"
    r"(?![A-Za-z0-9_.-])"
)

_KNOWN_EXTENSIONS = {
    ".py",
    ".php",
    ".vue",
    ".js",
    ".jsx",
    ".ts",
    ".tsx",
    ".json",
    ".yml",
    ".yaml",
    ".toml",
    ".md",
    ".sql",
    ".css",
    ".scss",
    ".html",
    ".sh",
    ".txt",
    ".env",
    ".ini",
    ".cfg",
    ".xml",
    ".go",
    ".rs",
    ".java",
    ".kt",
    ".c",
    ".h",
    ".cpp",
    ".rb",
}


def _strip_noise(text: str) -> str:
    """Remove UUIDs, URLs and hex colours so they are not mistaken for commits."""
    cleaned = _UUID_RE.sub(" ", text)
    cleaned = _URL_RE.sub(" ", cleaned)
    cleaned = _HEX_COLOR_RE.sub(" ", cleaned)
    return cleaned


def extract_claimed_commits(text: str, repo: Path | None = None) -> list[str]:
    """Extract candidate Git commit SHAs from the report text (7-40 hex characters).

    Tokens made only of digits or only of a-f letters look like dates or words, so they are skipped,
    unless `repo` is given and the token really resolves to a commit there (a SHA can legitimately be all digits).
    """
    cleaned = _strip_noise(text)
    found: list[str] = []
    seen: set[str] = set()
    for match in _COMMIT_TOKEN_RE.finditer(cleaned):
        token = match.group(1).lower()
        # Exclude pure numbers (e.g. 20261118) and words made only of a-f letters (e.g. "deadbeef")
        has_digit = any(ch.isdigit() for ch in token)
        has_hex_letter = any(ch in "abcdef" for ch in token)
        if not (has_digit and has_hex_letter):
            if repo is None or not run_git(repo, ["cat-file", "-e", f"{token}^{{commit}}"])[0]:
                continue
        if token not in seen:
            seen.add(token)
            found.append(token)
    return found


def extract_claimed_paths(text: str, self_rel_path: str | None = None) -> list[str]:
    """Extract relative file paths mentioned in the report."""
    cleaned = _URL_RE.sub(" ", text)
    found: list[str] = []
    seen: set[str] = set()
    for match in _PATH_RE.finditer(cleaned):
        raw = match.group(1).removeprefix("./")
        if raw.startswith("..."):  # shortened path ("…/Tenant/X.php"): keep the part that can be matched
            raw = raw[3:].lstrip("/")
            if "/" not in raw:
                continue
        if raw.startswith(("tmp/", "/tmp/", "home/", "usr/", "etc/", "var/")):
            continue
        suffix = Path(raw).suffix.lower()
        if suffix not in _KNOWN_EXTENSIONS:
            continue
        if self_rel_path and raw == self_rel_path:
            continue
        if raw not in seen:
            seen.add(raw)
            found.append(raw)
    return found


def _verify_commit(repo_path: Path, sha: str) -> dict[str, Any]:
    """Check one commit SHA against Git: does it exist, is it on HEAD, and which files does it touch."""
    ok_type, type_out, _ = run_git(repo_path, ["cat-file", "-t", sha])
    if not ok_type or type_out.strip() != "commit":
        return {
            "claimed": sha,
            "exists": False,
            "on_head": False,
            "full_sha": None,
            "subject": None,
            "files": [],
        }

    ok_full, full_out, _ = run_git(repo_path, ["rev-parse", sha])
    full_sha = full_out.strip() if ok_full else sha

    ok_anc, _, _ = run_git(repo_path, ["merge-base", "--is-ancestor", full_sha, "HEAD"])
    ok_subj, subj_out, _ = run_git(repo_path, ["show", "-s", "--format=%s", full_sha])
    ok_files, files_out, _ = run_git(
        repo_path, ["diff-tree", "--no-commit-id", "--name-only", "-r", "--root", full_sha]
    )
    files = [line.strip() for line in files_out.splitlines() if line.strip()] if ok_files else []

    return {
        "claimed": sha,
        "exists": True,
        "on_head": ok_anc,
        "full_sha": full_sha,
        "subject": subj_out.strip() if ok_subj else None,
        "files": files,
    }


def _resolve_repo_relative(repo_path: Path, path_str: str) -> str | None:
    """Try to match a shortened path (e.g. `tasks/task_files.py`) with a real path in the repo."""
    if (repo_path / path_str).exists():
        return path_str
    return None


def audit_report(
    repo_path: Path,
    report_path: Path,
    base_ref: str | None = None,
) -> dict[str, Any]:
    """Deterministically compare the claims of a Markdown report with the real Git state."""
    repo = repo_path.resolve()
    report = report_path if report_path.is_absolute() else (repo / report_path)
    report = report.resolve()

    if not report.is_file():
        return {
            "ok": False,
            "error": f"Report does not exist: {report}",
            "verdict": "ERROR",
        }

    try:
        self_rel = str(report.relative_to(repo))
    except ValueError:
        self_rel = None

    text = report.read_text(encoding="utf-8", errors="replace")
    claimed_commits = extract_claimed_commits(text, repo)
    claimed_paths = extract_claimed_paths(text, self_rel_path=self_rel)

    commit_results = [_verify_commit(repo, sha) for sha in claimed_commits]
    valid_commits = [c for c in commit_results if c["exists"]]
    missing_commits = [c for c in commit_results if not c["exists"]]
    off_head_commits = [c for c in valid_commits if not c["on_head"]]

    git_state = read_git_state(repo)
    dirty_set = set(git_state.changed_files) | set(git_state.untracked_files)

    # Determine the real Git scope of changes against which file claims are compared
    actual_touched: set[str] = set()
    comparison_scope: str

    if base_ref:
        ok_diff, diff_out, _ = run_git(repo, ["diff", "--name-only", f"{base_ref}...HEAD"])
        if ok_diff:
            actual_touched.update(line.strip() for line in diff_out.splitlines() if line.strip())
        actual_touched.update(dirty_set)
        comparison_scope = f"diff {base_ref}...HEAD + dirty working tree"
    elif valid_commits:
        for commit in valid_commits:
            actual_touched.update(commit["files"])
        actual_touched.update(dirty_set)
        comparison_scope = f"{len(valid_commits)} mentioned commit(s) + dirty working tree"
    else:
        ok_head, head_out, _ = run_git(
            repo, ["diff-tree", "--no-commit-id", "--name-only", "-r", "--root", "HEAD"]
        )
        if ok_head:
            actual_touched.update(line.strip() for line in head_out.splitlines() if line.strip())
        actual_touched.update(dirty_set)
        comparison_scope = "HEAD commit + dirty working tree (the report named no valid commit)"

    # Do not report the report itself as an "unreported change"
    if self_rel:
        actual_touched.discard(self_rel)

    files_verified: list[dict[str, Any]] = []
    files_not_touched: list[dict[str, Any]] = []
    matched_actual: set[str] = set()

    for claimed in claimed_paths:
        # Exact match or suffix match (npr. `tasks/task_files.py` → `src/.../tasks/task_files.py`)
        exact_hit = claimed in actual_touched
        suffix_hits = [p for p in actual_touched if p.endswith("/" + claimed)] if not exact_hit else []
        if exact_hit:
            matched_actual.add(claimed)
            files_verified.append({"claimed": claimed, "matched_path": claimed, "match": "exact"})
        elif len(suffix_hits) == 1:
            matched_actual.add(suffix_hits[0])
            files_verified.append(
                {"claimed": claimed, "matched_path": suffix_hits[0], "match": "suffix"}
            )
        else:
            exists_in_repo = _resolve_repo_relative(repo, claimed) is not None
            files_not_touched.append(
                {
                    "claimed": claimed,
                    "exists_in_repo": exists_in_repo,
                }
            )

    unreported_changes = sorted(actual_touched - matched_actual)

    # Deterministic verdict
    if not claimed_commits and not claimed_paths:
        verdict = "NO_CLAIMS_FOUND"
    elif missing_commits or off_head_commits:
        verdict = "CLAIM_MISMATCH"
    elif any(not item["exists_in_repo"] for item in files_not_touched):
        verdict = "CLAIM_MISMATCH"
    elif unreported_changes or files_not_touched:
        verdict = "VERIFIED_WITH_WARNINGS"
    else:
        verdict = "VERIFIED"

    return {
        "ok": True,
        "repo_path": str(repo),
        "report_path": self_rel or str(report),
        "comparison_scope": comparison_scope,
        "verdict": verdict,
        "summary": {
            "commits_claimed": len(claimed_commits),
            "commits_valid": len(valid_commits),
            "commits_missing": len(missing_commits),
            "commits_off_head": len(off_head_commits),
            "files_claimed": len(claimed_paths),
            "files_verified": len(files_verified),
            "files_not_touched": len(files_not_touched),
            "unreported_changes": len(unreported_changes),
        },
        "commits": commit_results,
        "files_verified": files_verified,
        "files_not_touched": files_not_touched,
        "unreported_changes": unreported_changes,
    }
