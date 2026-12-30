"""Commit message policy checks (`commit_rules`).

Disabled by default (does nothing unless `commit_rules` is configured in `.devtruth/config.json`).
Purely read-only: inspects `git log <base>..<branch>` and never modifies commits.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from devtruth.git_truth import run_git

DEFAULT_IMPERATIVE_EXCEPTIONS = {
    "pass", "process", "access", "address", "bypass", "suppress", "express",
    "focus", "compress", "dismiss", "assess", "cross", "miss", "guess", "stress",
    "press", "bless", "class", "this", "is", "as", "has", "was", "does", "us", "its", "his",
    "js", "ts", "css", "tls", "dns", "https", "redis", "postgres", "status", "progress", "alias",
}


def summarize_findings(findings: list[dict[str, Any]]) -> dict[str, int]:
    counts = {"block": 0, "warn": 0}
    for f in findings:
        sev = f.get("severity", "warn")
        if sev in counts:
            counts[sev] += 1
    return counts


def check_commit_rules(commits: list[dict[str, str]], rules: dict[str, Any]) -> list[dict[str, Any]]:
    """Evaluate `commit_rules` against a list of `{sha, subject, body}` dicts."""
    if not commits or not rules:
        return []

    severity = rules.get("severity", "warn")
    max_chars = rules.get("max_subject_chars")
    forbid_subj = [re.compile(p) for p in (rules.get("forbid_subject_patterns") or [])]
    forbid_body = [re.compile(p, re.IGNORECASE) for p in (rules.get("forbid_body_patterns") or [])]
    single_line = bool(rules.get("single_line", False))
    imperative = bool(rules.get("imperative_check", False))
    exc_words = {
        w.lower() for w in (rules.get("imperative_exceptions") or [])
    } | DEFAULT_IMPERATIVE_EXCEPTIONS

    findings: list[dict[str, Any]] = []
    for c in commits:
        sha = (c.get("sha") or "")[:9]
        subject = (c.get("subject") or "").strip()
        body = c.get("body") or ""
        full_text = f"{subject}\n{body}"

        if isinstance(max_chars, int) and max_chars > 0 and len(subject) > max_chars:
            findings.append({
                "sha": sha,
                "rule": "max_subject_chars",
                "severity": severity,
                "subject": subject,
                "message": f"Subject is {len(subject)} chars (max {max_chars}).",
            })

        for pat in forbid_subj:
            if pat.search(subject):
                findings.append({
                    "sha": sha,
                    "rule": "forbid_subject_patterns",
                    "severity": severity,
                    "subject": subject,
                    "message": f"Subject matches forbidden pattern `{pat.pattern}`.",
                })

        if single_line and body.strip():
            findings.append({
                "sha": sha,
                "rule": "single_line",
                "severity": severity,
                "subject": subject,
                "message": "Commit has a non-empty body (expected single-line commit).",
            })

        for pat in forbid_body:
            if pat.search(full_text):
                findings.append({
                    "sha": sha,
                    "rule": "forbid_body_patterns",
                    "severity": severity,
                    "subject": subject,
                    "message": f"Commit message matches forbidden pattern `{pat.pattern}`.",
                })

        if imperative and subject:
            first = re.sub(r"^[^A-Za-z]+|[^A-Za-z]+$", "", subject.split()[0]).lower()
            if (
                len(first) > 2
                and first not in exc_words
                and (first.endswith("ed") or first.endswith("ing") or first.endswith("s"))
            ):
                findings.append({
                    "sha": sha,
                    "rule": "imperative_check",
                    "severity": severity,
                    "subject": subject,
                    "message": f"First word `{first}` does not look imperative (ends with ed/ing/s).",
                })

    return findings


def scan_branch_commit_rules(
    repo_path: Path,
    base_ref: str | None,
    branch: str,
    rules: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """Run `commit_rules` against all commits of `branch` above `base_ref`."""
    if not rules or not base_ref or base_ref == branch:
        return []
    ok, out, _ = run_git(
        repo_path,
        ["log", "--format=%H%x00%s%x00%b%x1e", f"{base_ref}..{branch}"],
        timeout=15,
    )
    if not ok or not out:
        return []
    commits: list[dict[str, str]] = []
    for rec in out.split("\x1e"):
        rec = rec.strip("\r\n")
        if not rec:
            continue
        parts = rec.split("\x00", 2)
        if len(parts) < 2:
            continue
        commits.append({
            "sha": parts[0].strip(),
            "subject": parts[1].strip(),
            "body": parts[2] if len(parts) > 2 else "",
        })
    return check_commit_rules(commits, rules)
