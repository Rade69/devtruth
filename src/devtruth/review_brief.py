"""Plain-text reviewer briefing (`devtruth review-brief <T-NN|branch>`).

Deterministic, read-only, no model call. Gathers commits, grouped line stats, risk paths,
diff rule hits, test trace, unconfirmed report claims, and a dynamic reviewer checklist.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from devtruth.config import format_config_source
from devtruth.gate import evaluate_gate
from devtruth.git_truth import run_git
from devtruth.report_audit import audit_report
from devtruth.work_items import collect_work_items, resolve_branch_target


def _folder_stats(repo_path: Path, base_ref: str | None, branch: str) -> list[tuple[str, int, int, int]]:
    """Return [(folder, file_count, insertions, deletions)] sorted by total churn."""
    if not base_ref or base_ref == branch:
        return []
    ok, out, _ = run_git(repo_path, ["diff", "--numstat", f"{base_ref}...{branch}"])
    if not ok or not out.strip():
        return []
    buckets: dict[str, list[int]] = {}
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        ins_s, del_s, fpath = parts[0], parts[1], parts[2]
        ins = int(ins_s) if ins_s.isdigit() else 0
        dels = int(del_s) if del_s.isdigit() else 0
        folder = fpath.rsplit("/", 1)[0] + "/" if "/" in fpath else "(root)/"
        b = buckets.setdefault(folder, [0, 0, 0])
        b[0] += 1
        b[1] += ins
        b[2] += dels
    rows = [(folder, vals[0], vals[1], vals[2]) for folder, vals in buckets.items()]
    rows.sort(key=lambda r: (-(r[2] + r[3]), r[0]))
    return rows


def _reviewer_checklist(files: list[str], diff_findings: list[dict[str, Any]]) -> list[str]:
    """Derive a concrete checklist from the types of changed files and diff findings."""
    items: list[str] = []
    lower_files = [f.lower() for f in files]

    if any("migrations/" in f or f.endswith(".sql") for f in lower_files):
        items.append(
            "Migration: verify `down()` rollback works, check index/constraint/key names, FK nullability/`onDelete`, and safety on existing data."
        )
    if any("routes/" in f or "controller" in f or "/api/" in f for f in lower_files):
        items.append(
            "Routes/Controllers: verify authorization/permissions, tenant isolation, input validation, and error status codes."
        )
    if (
        any("log" in f or "exception" in f for f in lower_files)
        or any(d.get("id") == "log-sensitive-var" for d in diff_findings)
    ):
        items.append(
            "Logging/Exceptions: verify no document text, query text, user input, or secrets leak into logs or error responses."
        )
    if any(f.startswith("lang/") and f.endswith(".json") for f in lower_files) or any(
        "/locales/" in f or "/i18n/" in f for f in lower_files
    ):
        items.append(
            "Translations: verify all 4 `lang/*.json` files (e.g. `bs`, `en`, `hr`, `sr`) have matching keys and no unused duplicates."
        )
    if any(
        f.startswith(("tests/", "test/")) or f.endswith(("test.php", "_test.py")) or ".spec." in f or ".test." in f
        for f in lower_files
    ):
        items.append(
            "Tests: confirm new tests fail without the fix (no tautologies) and fixtures contain no real sensitive data (IBAN/JIB/secrets)."
        )
    if any(d.get("severity") == "block" for d in diff_findings):
        items.append(
            "Diff rules (BLOCK): inspect every blocking finding listed above before approving any transfer."
        )
    if not items:
        items.append(
            "General: review changed files for scope creep, edge cases, error handling, and missing tests."
        )
    return items


def build_review_brief(repo_path: Path, target: str) -> str:
    """Build a plain-text briefing packet for an independent reviewer (no model call)."""
    repo = repo_path.resolve()
    branch = resolve_branch_target(repo, target)
    data = collect_work_items(repo, branches=[branch], ignore=[])
    if not data["items"]:
        raise ValueError(f"Branch `{branch}` does not exist in {repo}.")
    item = data["items"][0]
    git = item["git"]
    base_ref = git.get("base_ref") or data.get("base_branch")
    gate = evaluate_gate(repo, branch)
    risk = item.get("risk") or {}
    te = item.get("test_evidence") or {}
    tc = item.get("test_claim_check") or {}
    report = item.get("report")
    diff_findings = item.get("diff_findings") or []

    lines: list[str] = []
    title = f"[{item['task_key']}] {item['title']}" if item.get("task_key") else item["title"]
    lines.append(f"# Review brief: {title}")
    lines.append("")
    lines.append(f"Branch:   {branch} @ {item['head_sha']}")
    lines.append(f"Base:     {base_ref or '—'}")
    lines.append(f"Worktree: {item.get('worktree_path') or '—'}  (dirty: {git.get('dirty_count', 0)})")
    lines.append(format_config_source(data.get("config_source")))
    if git.get("eol_only_count"):
        lines.append(f"Line endings only: {git['eol_only_count']} file(s), not counted as dirty")
    merge_out = (git.get("merge_vs_default") or {}).get("outcome") or "—"
    lines.append(f"Merge:    {merge_out}")
    lines.append(f"Gate:     {gate['verdict']} (exit {gate['exit_code']})")
    if item.get("implementer_check"):
        lines.append(f"Note:     {item['implementer_check']['message']}")
    lines.append("")

    # Commits
    lines.append(f"## Commits above `{base_ref or '—'}` ({git.get('commit_count', 0)})")
    if base_ref and base_ref != branch and git.get("commit_count", 0) > 0:
        ok_log, log_out, _ = run_git(repo, ["log", "--format=%h %s", "-n", "40", f"{base_ref}..{branch}"])
        if ok_log and log_out.strip():
            for cline in log_out.strip().splitlines():
                lines.append(f"- {cline}")
        else:
            lines.append("- (no commits found)")
    else:
        lines.append("- (no own commits above base)")
    lines.append("")

    # Files grouped by folder
    fstats = _folder_stats(repo, base_ref, branch)
    lines.append(
        f"## Files by folder ({git.get('files_count', 0)} files, +{git.get('insertions', 0)}/-{git.get('deletions', 0)})"
    )
    if fstats:
        for folder, cnt, ins, dels in fstats:
            lines.append(f"- {folder} ({cnt} file(s), +{ins}/-{dels})")
    else:
        lines.append("- (no diff vs base)")
    lines.append("")

    # Risk
    lines.append(f"## Risk ({risk.get('level', 'n/a')})")
    if risk.get("reasons"):
        for r in risk["reasons"]:
            lines.append(f"- {r}")
    else:
        lines.append("- No risk threshold or sensitive-path triggers (after `risk_exclude`).")
    lines.append("")

    # Diff rules hits
    lines.append(f"## Diff rules ({len(diff_findings)} hit(s))")
    if diff_findings:
        for df in diff_findings[:30]:
            loc = f"{df['file']}:{df['line']}" if df.get("line") else df["file"]
            lines.append(f"- [{df['severity'].upper()}] {df['id']} — {loc}: {df['message']}")
    else:
        lines.append("- No diff rule hits.")
    lines.append("")

    # Test trace
    lines.append("## Test evidence")
    if te.get("sources"):
        top = te["sources"][0]
        known_f = te.get("known_failed", top.get("known_failed", 0))
        new_f = te.get("new_failed", top.get("new_failed", top["failed"]))
        lines.append(
            f"- Level: {te.get('level')} | trace: `{top['path']}` ({top['kind']}) | "
            f"{top['total']} {top['unit']}, {top['failed']} failed ({known_f} known, {new_f} new) | "
            f"test files covered: {top['changed_tests_covered']}/{top['changed_tests_total']}"
        )
        for nf in (te.get("new_failures") or [])[:10]:
            lines.append(f"  - NEW FAIL: {nf}")
        for kf in (te.get("known_failures") or [])[:10]:
            lines.append(f"  - KNOWN FAIL: {kf}")
    else:
        lines.append(f"- Level: {te.get('level', 'NONE')} — {te.get('reason', 'no trace found')}")
    if tc.get("verdict") and tc["verdict"] != "NO_CLAIM":
        lines.append(f"- Report claim check: {tc['verdict']} — {tc.get('detail', '')}")
    lines.append("")

    # Report claims not confirmed
    lines.append("## Report claims not confirmed")
    if not report:
        lines.append("- No implementation report found for this branch.")
    else:
        audit = audit_report(repo, Path(report["path"]), branch=branch, root=report.get("root"))
        lines.append(
            f"- Report: `{report['path']}` (agent: {report.get('agent') or '—'}, "
            f"work_status: {report.get('work_status') or '—'}, check-report: {audit.get('verdict')})"
        )
        items_unconfirmed = audit.get("action_items") or []
        if items_unconfirmed:
            for ai in items_unconfirmed:
                lines.append(f"- {ai}")
        else:
            lines.append("- All checked commits and file claims are confirmed.")
    lines.append("")

    # Dynamic checklist
    lines.append("## What the reviewer must check")
    for chk in _reviewer_checklist(git.get("files") or [], diff_findings):
        lines.append(f"- [ ] {chk}")

    return "\n".join(lines).rstrip() + "\n"
