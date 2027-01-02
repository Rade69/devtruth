"""Pre-transfer gate (`devtruth gate <T-NN|branch>` and `devtruth gate --all`).

Reports facts across deterministic checks (a)-(h) and summarizes whether a branch is
`READY`, `TRANSFERRED`, `PARTIALLY_TRANSFERRED`, `READY_WITH_NOTES` or `NOT_READY`.
It never merges, approves, or decides for the owner.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from devtruth.config import load_config
from devtruth.git_truth import detect_default_branch, run_git
from devtruth.report_audit import audit_report
from devtruth.work_items import collect_work_items, resolve_branch_target

EXIT_CODES = {
    "READY": 0,
    "TRANSFERRED": 0,
    "READY_WITH_NOTES": 1,
    "PARTIALLY_TRANSFERRED": 1,
    "NOT_READY": 2,
}


def _untransferred_commits(repo: Path, base_ref: str | None, branch: str, transfer: dict[str, Any]) -> list[dict[str, str]]:
    """Return list of commits on `branch` above `base_ref` that are not exact patch-id transferred."""
    if not base_ref or base_ref == branch:
        return []
    matched_patch = {m["sha"] for m in (transfer.get("matched") or []) if m.get("match") == "patch" and m.get("sha")}
    matched_subj = {m["sha"]: m.get("as") for m in (transfer.get("matched") or []) if m.get("match") == "subject" and m.get("sha")}
    ok, out, _ = run_git(repo, ["log", "--format=%H%x00%s", f"{base_ref}..{branch}"])
    if not ok or not out.strip():
        return []
    pending: list[dict[str, str]] = []
    for line in out.splitlines():
        parts = line.split("\x00", 1)
        if len(parts) < 2:
            continue
        sha, subj = parts[0].strip(), parts[1].strip()
        short = sha[:9]
        if any(short.startswith(m) or m.startswith(short) for m in matched_patch):
            continue
        likely_as = next((v for k, v in matched_subj.items() if short.startswith(k) or k.startswith(short)), None)
        pending.append({
            "sha": short,
            "subject": subj,
            "status": "likely_transferred" if likely_as else "pending",
            "likely_as": likely_as or "",
        })
    return pending


def _line_endings_check(git: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "i", "name": "line_endings", "status": "warn",
        "detail": f"{git['eol_only_count']} file(s) in the branch worktree differ only in line endings (not counted)",
    }


def _primary_reason(verdict: str, checks: list[dict[str, Any]]) -> str:
    if verdict == "TRANSFERRED":
        return "transferred"
    if verdict == "PARTIALLY_TRANSFERRED":
        return "dirty" if any(c.get("name") == "worktree" for c in checks) else "partial"
    if verdict == "READY":
        return "clean"
    order = {"merge": "conflict", "report": "report", "tests": "tests", "review": "review",
             "worktree": "dirty", "diff_rules": "diff_rules", "commit_rules": "commit_rules",
             "owned_keys": "owned_keys", "transfer": "likely", "line_endings": "line_endings"}
    for wanted_status in ("fail", "warn"):
        for c in checks:
            if c.get("status") == wanted_status:
                if c.get("name") == "tests" and "STALE" in (c.get("detail") or ""):
                    return "stale"
                return order.get(c.get("name", ""), c.get("name", "notes"))
    return "notes"


def _evaluate_item(
    repo: Path,
    target: str,
    item: dict[str, Any],
    base_branch: str | None,
    config_source: str = "default",
) -> dict[str, Any]:
    branch = item["branch"]
    git = item["git"]
    transfer = item.get("transfer") or {}
    t_state = transfer.get("state", "none")
    integration_ref = transfer.get("integration_ref") or base_branch or git.get("base_ref") or "base"

    # Fast-path: ALL commits already transferred by exact patch-id -> TRANSFERRED (exit 0),
    # unless uncommitted work is left behind in the worktree -> PARTIALLY_TRANSFERRED (exit 1)
    if t_state == "transferred":
        n = transfer.get("transferred", 0)
        checks = [{
            "id": "t", "name": "transfer", "status": "pass",
            "detail": f"{n} of {n} commit(s) transferred to `{integration_ref}` (patch-id match); conflict and review checks skipped",
        }]
        verdict = "TRANSFERRED"
        if git.get("dirty_count", 0):
            verdict = "PARTIALLY_TRANSFERRED"
            checks.append({
                "id": "d", "name": "worktree", "status": "warn",
                "detail": f"{git['dirty_count']} uncommitted file(s) were NOT transferred "
                          f"({', '.join((git.get('dirty_sample') or [])[:5])})",
            })
        if git.get("eol_only_count"):
            checks.append(_line_endings_check(git))
        return {
            "repo_path": str(repo),
            "config_source": config_source,
            "target": target,
            "task_key": item.get("task_key"),
            "title": item.get("title"),
            "branch": branch,
            "head_sha": item.get("head_sha"),
            "base_ref": git.get("base_ref"),
            "transfer_state": t_state,
            "verdict": verdict,
            "exit_code": EXIT_CODES[verdict],
            "primary_reason": _primary_reason(verdict, checks),
            "checks": checks,
            "untransferred_commits": [],
            "diff_findings": [],
            "commit_findings": [],
            "owned_key_findings": [],
            "notes": [],
            "note": "Facts only; merge/transfer approval belongs to the owner.",
        }

    # Partial transfer: some exact patch-ids transferred, some still pending/likely -> PARTIALLY_TRANSFERRED (exit 1)
    if t_state == "partial":
        tr_n = transfer.get("transferred", 0)
        lk_n = transfer.get("likely", 0)
        pd_n = transfer.get("pending", 0)
        total_n = tr_n + lk_n + pd_n
        untransferred = _untransferred_commits(repo, integration_ref, branch, transfer)
        checks = [{
            "id": "t", "name": "transfer", "status": "warn",
            "detail": (
                f"{tr_n} of {total_n} commit(s) transferred to `{integration_ref}` "
                f"({lk_n} likely by subject, {pd_n} pending)"
            ),
            "untransferred_commits": untransferred,
        }]
        return {
            "repo_path": str(repo),
            "config_source": config_source,
            "target": target,
            "task_key": item.get("task_key"),
            "title": item.get("title"),
            "branch": branch,
            "head_sha": item.get("head_sha"),
            "base_ref": git.get("base_ref"),
            "transfer_state": t_state,
            "verdict": "PARTIALLY_TRANSFERRED",
            "exit_code": EXIT_CODES["PARTIALLY_TRANSFERRED"],
            "primary_reason": "partial",
            "checks": checks,
            "untransferred_commits": untransferred,
            "diff_findings": item.get("diff_findings") or [],
            "commit_findings": item.get("commit_findings") or [],
            "owned_key_findings": item.get("owned_key_findings") or [],
            "notes": [],
            "note": "Facts only; merge/transfer approval belongs to the owner.",
        }

    te = item.get("test_evidence") or {}
    verify = item.get("verify") or {}
    report = item.get("report")
    risk = item.get("risk") or {}
    diff_findings = item.get("diff_findings") or []
    diff_sum = item.get("diff_findings_summary") or {"block": 0, "warn": 0, "info": 0}
    commit_findings = item.get("commit_findings") or []
    commit_sum = item.get("commit_findings_summary") or {"block": 0, "warn": 0}
    owned_findings = item.get("owned_key_findings") or []

    checks: list[dict[str, Any]] = []
    notes: list[str] = []

    if t_state == "likely_transferred":
        lk_n = transfer.get("likely", 0)
        notes.append(
            f"likely_transferred: {lk_n} commit(s) matched `{integration_ref}` by subject only (patch differs; NOT marked TRANSFERRED)."
        )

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
        not_run = te.get("changed_tests_missing") or []
        if not_run:
            checks.append({
                "id": "a", "name": "tests", "status": "warn",
                "detail": f"fresh trace passes, but no trace shows that {len(not_run)} test file(s) changed by the "
                          f"branch ran ({', '.join(not_run[:5])})",
                "known_failures": te.get("known_failures") or [],
                "new_failures": [],
            })
        elif known_f:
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
        not_run = te.get("changed_tests_missing") or []
        checks.append({
            "id": "a", "name": "tests", "status": "warn" if not_run else "pass",
            "detail": "local verify stamp is FRESH_PASS" + (
                f", but no trace shows that {len(not_run)} test file(s) changed by the branch ran "
                f"({', '.join(not_run[:5])})" if not_run else ""),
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
    if not report:
        checks.append({
            "id": "b", "name": "report", "status": "fail",
            "detail": "no implementation report found for this branch",
        })
    else:
        audit = audit_report(repo, Path(report["path"]), branch=branch, root=report.get("root"))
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
            if r.get("qualified", True)  # `review_independent` is already applied here
        ]
        unsigned = [r["path"] for r in (item.get("reviews") or []) if r.get("independent", True) is None]
        if not indep:
            checks.append({
                "id": "c", "name": "review", "status": "fail",
                "detail": f"RISKY change without an independent review ({'; '.join(risk.get('reasons') or [])})"
                          + (f"; not counted, the reviewer or the implementer is not named: {', '.join(unsigned[:3])}" if unsigned else ""),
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
                "detail": (f"independent review present: {names}" if any(r.get("independent", True) for r in indep)
                           else f"review present: {names} (independence not required, `review_independent` is off)"),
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
    base_label = base_branch or git.get("base_ref") or "base"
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

    # (g) commit_rules (only reported when findings exist)
    if commit_sum.get("block", 0) > 0:
        checks.append({
            "id": "g", "name": "commit_rules", "status": "fail",
            "detail": f"{commit_sum['block']} blocking commit rule violation(s)",
            "findings": commit_findings[:20],
        })
    elif commit_sum.get("warn", 0) > 0:
        checks.append({
            "id": "g", "name": "commit_rules", "status": "warn",
            "detail": f"{commit_sum['warn']} commit rule warning(s)",
            "findings": commit_findings[:20],
        })

    # (h) owned_key_files (only reported when findings exist)
    ok_blocks = sum(1 for f in owned_findings if f.get("severity") == "block")
    if ok_blocks:
        checks.append({
            "id": "h", "name": "owned_keys", "status": "fail",
            "detail": f"{ok_blocks} blocking owned-key violation(s)",
            "findings": owned_findings[:20],
        })
    elif owned_findings:
        checks.append({
            "id": "h", "name": "owned_keys", "status": "warn",
            "detail": f"{len(owned_findings)} owned-key warning(s)",
            "findings": owned_findings[:20],
        })

    # (i) Line-ending-only differences: not work, but a CRLF script can still break, so say it
    if git.get("eol_only_count"):
        checks.append(_line_endings_check(git))

    if any(c["status"] == "fail" for c in checks):
        verdict = "NOT_READY"
    elif any(c["status"] == "warn" for c in checks):
        verdict = "READY_WITH_NOTES"
    else:
        verdict = "READY"

    if item.get("implementer_check"):
        notes.append(item["implementer_check"]["message"])

    return {
        "repo_path": str(repo),
        "config_source": config_source,
        "target": target,
        "task_key": item.get("task_key"),
        "title": item.get("title"),
        "branch": branch,
        "head_sha": item.get("head_sha"),
        "base_ref": git.get("base_ref"),
        "transfer_state": t_state,
        "verdict": verdict,
        "exit_code": EXIT_CODES[verdict],
        "primary_reason": _primary_reason(verdict, checks),
        "checks": checks,
        "untransferred_commits": [],
        "diff_findings": diff_findings,
        "commit_findings": commit_findings,
        "owned_key_findings": owned_findings,
        "notes": notes,
        "note": "Facts only; merge/transfer approval belongs to the owner.",
    }


def evaluate_gate(repo_path: Path, target: str) -> dict[str, Any]:
    """Evaluate gate checks for a task key or branch name."""
    repo = repo_path.resolve()
    branch = resolve_branch_target(repo, target)
    data = collect_work_items(repo, branches=[branch], ignore=[], hide_transferred=False)
    if not data["items"]:
        raise ValueError(f"Branch `{branch}` does not exist in {repo}.")
    return _evaluate_item(
        repo,
        target,
        data["items"][0],
        data.get("base_branch"),
        config_source=data.get("config_source", "default"),
    )


# A few dozen branches are all checked; a repository with hundreds would take many minutes, so only the newest are.
CHECK_ALL_UP_TO = 60
RECENT_WHEN_MORE = 30


def evaluate_gate_all(repo_path: Path, include_transferred: bool = False, limit: int | None = None) -> dict[str, Any]:
    """Run gate across all active branches (with a task, a report or a worktree) and return a summary table payload."""
    repo = repo_path.resolve()
    if limit is None:
        ok, out, _ = run_git(repo, ["for-each-ref", "--format=%(refname)", "refs/heads"])
        if ok and len(out.splitlines()) > CHECK_ALL_UP_TO:
            limit = RECENT_WHEN_MORE
    data = collect_work_items(repo, limit=limit, hide_transferred=False)
    cfg = load_config(repo)
    main_branches = {cfg.default_branch or detect_default_branch(repo), data.get("base_branch")}
    rows: list[dict[str, Any]] = []
    for item in data["items"]:
        if item["branch"] in main_branches:  # nothing to hand over: it is where work is handed over to
            continue
        if item["git"].get("long_lived") or item["git"].get("merged"):
            continue
        if not (item.get("task_file") or item.get("report") or item.get("worktree_path")):
            continue
        if not include_transferred and item.get("state") == "TRANSFERRED":
            continue
        g = _evaluate_item(
            repo,
            item.get("task_key") or item["branch"],
            item,
            data.get("base_branch"),
            config_source=cfg.source,
        )
        rows.append({
            "task_key": g.get("task_key") or "—",
            "branch": g["branch"],
            "verdict": g["verdict"],
            "primary_reason": g["primary_reason"],
            "exit_code": g["exit_code"],
        })
    worst = max((r["exit_code"] for r in rows), default=0)
    return {
        "repo_path": str(repo),
        "config_source": cfg.source,
        "base_branch": data.get("base_branch"),
        "include_transferred": include_transferred,
        "branches_checked": data["branches_checked"],
        "branches_total": data["branches_total"],
        "rows": rows,
        "worst_exit_code": worst,
    }
