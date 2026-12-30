"""Pre-transfer gate (`devtruth gate <T-NN|branch>`).

Reports facts across six deterministic checks (a)-(f) and summarizes whether a branch is
`READY`, `READY_WITH_NOTES` or `NOT_READY`. It never merges, approves, or decides for the owner.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from devtruth.report_audit import audit_report
from devtruth.work_items import collect_work_items, resolve_branch_target

EXIT_CODES = {
    "READY": 0,
    "READY_WITH_NOTES": 1,
    "NOT_READY": 2,
}


def evaluate_gate(repo_path: Path, target: str) -> dict[str, Any]:
    """Evaluate checks (a)-(f) for a task key or branch name."""
    repo = repo_path.resolve()
    branch = resolve_branch_target(repo, target)
    data = collect_work_items(repo, branches=[branch], ignore=[])
    if not data["items"]:
        raise ValueError(f"Branch `{branch}` does not exist in {repo}.")
    item = data["items"][0]
    git = item["git"]
    te = item.get("test_evidence") or {}
    verify = item.get("verify") or {}
    report = item.get("report")
    risk = item.get("risk") or {}
    chain = item.get("review_chain") or {}
    diff_findings = item.get("diff_findings") or []
    diff_sum = item.get("diff_findings_summary") or {"block": 0, "warn": 0, "info": 0}

    checks: list[dict[str, Any]] = []

    # (a) Test trace fresh and no NEW failures
    te_level = te.get("level", "NONE")
    known_f = te.get("known_failed", 0)
    new_f = te.get("new_failed", 0)
    vf = verify.get("freshness")
    if vf == "FRESH_FAIL":
        checks.append({
            "id": "a", "name": "tests", "status": "fail",
            "detail": f"verify stamp is FRESH_FAIL ({verify.get('reason', '')})",
        })
    elif te_level == "FRESH_FAIL":
        checks.append({
            "id": "a", "name": "tests", "status": "fail",
            "detail": f"fresh trace has {new_f} new failure(s) ({known_f} known)",
            "known_failures": te.get("known_failures") or [],
            "new_failures": te.get("new_failures") or [],
        })
    elif te_level == "FRESH_PASS":
        if known_f:
            checks.append({
                "id": "a", "name": "tests", "status": "warn",
                "detail": f"fresh trace passes new tests ({known_f} known failure(s), 0 new)",
                "known_failures": te.get("known_failures") or [],
                "new_failures": [],
            })
        else:
            checks.append({
                "id": "a", "name": "tests", "status": "pass",
                "detail": "fresh trace with 0 failures",
            })
    elif vf == "FRESH_PASS":
        checks.append({
            "id": "a", "name": "tests", "status": "pass",
            "detail": "local verify stamp is FRESH_PASS",
        })
    elif te_level == "STALE":
        checks.append({
            "id": "a", "name": "tests", "status": "fail",
            "detail": "test trace is STALE (code changed after the tests ran)",
        })
    else:
        checks.append({
            "id": "a", "name": "tests", "status": "warn",
            "detail": "no test trace or verify stamp found (cannot confirm tests ran)",
        })

    # (b) Report exists, check-report has no CLAIM_MISMATCH, work_status not blocked
    audit: dict[str, Any] | None = None
    if not report:
        checks.append({
            "id": "b", "name": "report", "status": "fail",
            "detail": "no implementation report found for this branch",
        })
    else:
        audit = audit_report(repo, Path(report["path"]), branch=branch)
        ws = report.get("work_status")
        verdict_r = audit.get("verdict")
        if ws == "blocked":
            checks.append({
                "id": "b", "name": "report", "status": "fail",
                "detail": f"report `{report['path']}` has work_status: blocked",
            })
        elif verdict_r == "CLAIM_MISMATCH":
            checks.append({
                "id": "b", "name": "report", "status": "fail",
                "detail": f"check-report verdict is CLAIM_MISMATCH for `{report['path']}`",
                "action_items": audit.get("action_items") or [],
            })
        elif ws == "partial":
            checks.append({
                "id": "b", "name": "report", "status": "warn",
                "detail": f"report `{report['path']}` has work_status: partial (check-report: {verdict_r})",
            })
        elif report.get("work_status_required") and ws is None:
            checks.append({
                "id": "b", "name": "report", "status": "warn",
                "detail": f"report `{report['path']}` is missing valid work_status",
            })
        elif verdict_r in ("VERIFIED_WITH_WARNINGS", "NO_CLAIMS_FOUND"):
            checks.append({
                "id": "b", "name": "report", "status": "warn",
                "detail": f"check-report verdict is {verdict_r} for `{report['path']}`",
                "action_items": audit.get("action_items") or [],
            })
        else:
            checks.append({
                "id": "b", "name": "report", "status": "pass",
                "detail": f"report `{report['path']}` verified ({verdict_r}, work_status: {ws or 'n/a'})",
            })

    # (c) For RISKY changes: independent review exists (not from implementer)
    if risk.get("level") == "high":
        indep = [
            r for r in (item.get("reviews") or [])
            if r.get("qualified", True) and r.get("independent", True)
        ]
        if not indep:
            checks.append({
                "id": "c", "name": "review", "status": "fail",
                "detail": f"RISKY change without an independent review ({'; '.join(risk.get('reasons') or [])})",
            })
        elif all(r.get("covers_head") is False for r in indep):
            names = ", ".join(dict.fromkeys(r.get("agent") or r["path"] for r in indep))
            checks.append({
                "id": "c", "name": "review", "status": "warn",
                "detail": f"independent review exists ({names}), but does not cover HEAD (stale)",
            })
        else:
            names = ", ".join(dict.fromkeys(r.get("agent") or r["path"] for r in indep))
            checks.append({
                "id": "c", "name": "review", "status": "pass",
                "detail": f"independent review present: {names}",
            })
    else:
        checks.append({
            "id": "c", "name": "review", "status": "pass",
            "detail": "not required (risk is normal)",
        })

    # (d) Clean worktree (no uncommitted files)
    dirty_count = git.get("dirty_count", 0)
    if dirty_count > 0:
        sample = ", ".join((git.get("dirty_sample") or [])[:5])
        checks.append({
            "id": "d", "name": "worktree", "status": "fail",
            "detail": f"{dirty_count} uncommitted file(s) in branch worktree ({sample})",
        })
    else:
        checks.append({
            "id": "d", "name": "worktree", "status": "pass",
            "detail": "worktree is clean (no uncommitted files)" if item.get("worktree_path") else "no active worktree (no uncommitted files)",
        })

    # (e) Merge vs base branch without conflicts
    merge = git.get("merge_vs_default") or {}
    outcome = merge.get("outcome") or "UNKNOWN"
    base_label = data.get("base_branch") or git.get("base_ref") or "base"
    if outcome == "CONFLICT":
        cpaths = merge.get("conflicted_paths") or []
        checks.append({
            "id": "e", "name": "merge", "status": "fail",
            "detail": f"CONFLICT with `{base_label}` ({len(cpaths)} file(s): {', '.join(cpaths[:5])})",
        })
    elif outcome == "UNKNOWN":
        checks.append({
            "id": "e", "name": "merge", "status": "warn",
            "detail": f"merge status with `{base_label}` is UNKNOWN ({merge.get('detail') or 'check git'})",
        })
    else:
        checks.append({
            "id": "e", "name": "merge", "status": "pass",
            "detail": f"clean merge vs `{base_label}` ({outcome})",
        })

    # (f) diff_rules without `block` hits
    if diff_sum.get("block", 0) > 0:
        blocks = [f for f in diff_findings if f.get("severity") == "block"]
        checks.append({
            "id": "f", "name": "diff_rules", "status": "fail",
            "detail": f"{diff_sum['block']} blocking diff rule hit(s) ({diff_sum.get('warn', 0)} warn)",
            "findings": blocks[:20],
        })
    elif diff_sum.get("warn", 0) > 0:
        warns = [f for f in diff_findings if f.get("severity") == "warn"]
        checks.append({
            "id": "f", "name": "diff_rules", "status": "warn",
            "detail": f"0 blocking, {diff_sum['warn']} warning diff rule hit(s)",
            "findings": warns[:20],
        })
    else:
        checks.append({
            "id": "f", "name": "diff_rules", "status": "pass",
            "detail": "no blocking or warning diff rule hits",
        })

    if any(c["status"] == "fail" for c in checks):
        verdict = "NOT_READY"
    elif any(c["status"] == "warn" for c in checks):
        verdict = "READY_WITH_NOTES"
    else:
        verdict = "READY"

    notes: list[str] = []
    if item.get("implementer_check"):
        notes.append(item["implementer_check"]["message"])

    return {
        "repo_path": str(repo),
        "target": target,
        "task_key": item.get("task_key"),
        "title": item.get("title"),
        "branch": branch,
        "head_sha": item.get("head_sha"),
        "base_ref": git.get("base_ref"),
        "verdict": verdict,
        "exit_code": EXIT_CODES[verdict],
        "checks": checks,
        "diff_findings": diff_findings,
        "notes": notes,
        "note": "Facts only; merge/transfer approval belongs to the owner.",
    }
