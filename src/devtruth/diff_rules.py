"""Deterministic content checks (`diff_rules`) run only against ADDED lines and new files.

Strictly read-only: reads `git diff --unified=0 --no-color <base>...<branch>` and never
executes code or modifies the repository.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from devtruth.config import matches_any_glob
from devtruth.git_truth import run_git

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def summarize_diff_findings(findings: list[dict[str, Any]]) -> dict[str, int]:
    counts = {"block": 0, "warn": 0, "info": 0}
    for f in findings:
        sev = f.get("severity", "info")
        if sev in counts:
            counts[sev] += 1
    return counts


def _compile_rules(rules: list[dict[str, Any]]) -> list[tuple[dict[str, Any], re.Pattern[str], list[str]]]:
    compiled: list[tuple[dict[str, Any], re.Pattern[str], list[str]]] = []
    for rule in rules:
        pat = re.compile(rule["pattern"])
        raw_paths = rule.get("paths") or []
        paths = [raw_paths] if isinstance(raw_paths, str) else list(raw_paths)
        compiled.append((rule, pat, paths))
    return compiled


def scan_diff_text(diff_text: str, rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Scan unified diff output against `diff_rules` (added lines and newly added file paths)."""
    if not diff_text or not rules:
        return []

    compiled = _compile_rules(rules)
    line_rules = [(r, p, paths) for r, p, paths in compiled if r.get("target", "line") != "path"]
    path_rules = [(r, p, paths) for r, p, paths in compiled if r.get("target", "line") == "path"]

    findings: list[dict[str, Any]] = []
    current_file: str | None = None
    is_new_file = False
    new_line_no = 0
    seen_new_paths: set[str] = set()

    def _check_path(fpath: str) -> None:
        if fpath in seen_new_paths:
            return
        seen_new_paths.add(fpath)
        for rule, pat, paths in path_rules:
            if paths and not matches_any_glob(fpath, paths):
                continue
            if pat.search(fpath):
                findings.append(
                    {
                        "id": rule["id"],
                        "severity": rule["severity"],
                        "file": fpath,
                        "line": None,
                        "match": fpath[:120],
                        "message": rule["message"],
                    }
                )

    for raw_line in diff_text.splitlines():
        if raw_line.startswith("diff --git "):
            current_file = None
            is_new_file = False
            new_line_no = 0
            continue
        if raw_line.startswith("new file mode "):
            is_new_file = True
            continue
        if raw_line.startswith("rename to ") and current_file is None:
            _check_path(raw_line.removeprefix("rename to ").strip())  # a pure rename has no `+++` line
            continue
        if raw_line.startswith("+++ "):
            target = raw_line[4:].strip()
            if target == "/dev/null":
                current_file = None
            else:
                current_file = target.removeprefix("b/")
                _check_path(current_file)
            continue
        if raw_line.startswith("@@ "):
            m = _HUNK_RE.match(raw_line)
            if m:
                new_line_no = int(m.group(1))
            continue
        if raw_line.startswith("+") and current_file:
            content = raw_line[1:]
            for rule, pat, paths in line_rules:
                if paths and not matches_any_glob(current_file, paths):
                    continue
                if pat.search(content):
                    findings.append(
                        {
                            "id": rule["id"],
                            "severity": rule["severity"],
                            "file": current_file,
                            "line": new_line_no,
                            "match": content.strip()[:120],
                            "message": rule["message"],
                        }
                    )
            new_line_no += 1
        elif raw_line.startswith(" ") and current_file:
            new_line_no += 1

    return findings


def scan_diff_rules(
    repo_path: Path,
    base_ref: str | None,
    branch: str,
    rules: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Run `diff_rules` on the added lines and new files of `base_ref...branch`."""
    if not base_ref or base_ref == branch or not rules:
        return []
    ok, diff_out, _ = run_git(
        repo_path,
        ["diff", "--unified=0", "--no-color", "--diff-filter=ACMRT", f"{base_ref}...{branch}"],
        timeout=20,
    )
    if not ok or not diff_out:
        return []
    return scan_diff_text(diff_out, rules)
