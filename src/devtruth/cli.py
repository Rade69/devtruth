"""CLI entry point for `devtruth`: the same data for the terminal, `--json` and the Web UI."""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
from pathlib import Path
from typing import Any

from devtruth.config import format_config_source
from devtruth.git_truth import (
    detect_default_branch,
    list_local_branches,
    list_markdown_reports,
    list_recent_commits,
    list_worktrees,
    read_git_state,
    run_git,
)
from devtruth.report_audit import audit_report
from devtruth.verify_stamp import read_verify_stamp, run_verify_and_stamp
from devtruth.work_items import collect_work_items


def _use_color() -> bool:
    return sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def _c(text: str, code: str) -> str:
    if not _use_color():
        return text
    return f"\033[{code}m{text}\033[0m"


def _fmt_age(seconds: int | None) -> str:
    if seconds is None:
        return "—"
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def collect_status_payload(repo_path: Path, limit: int | None = 15) -> dict[str, Any]:
    """One canonical source of truth for `devtruth status` (CLI, `--json` and Web UI)."""
    resolved = repo_path.resolve()
    state = read_git_state(resolved)
    default_branch = detect_default_branch(resolved) if state.observation_ok else None
    wt_info = (
        list_worktrees(resolved, default_branch, limit=limit)
        if state.observation_ok
        else {"items": [], "total_count": 0, "prunable_count": 0, "truncated": False}
    )
    br_info = (
        list_local_branches(resolved, default_branch, current_branch=state.branch, limit=limit)
        if state.observation_ok
        else {"items": [], "total_count": 0, "truncated": False}
    )
    worktrees = wt_info["items"]
    branches = br_info["items"]
    commits = list_recent_commits(resolved, limit=10) if state.observation_ok else []
    verify = read_verify_stamp(resolved, current_state=state)
    reports = list_markdown_reports(resolved, limit=40) if resolved.is_dir() else []

    conflict_branches = [
        b["name"]
        for b in branches
        if (b.get("merge_vs_default") or {}).get("outcome") == "CONFLICT"
    ]

    return {
        "repo_path": str(resolved),
        "default_branch": default_branch,
        "state": state.to_dict(),
        "verify": verify,
        "worktrees": worktrees,
        "branches": branches,
        "recent_commits": commits,
        "available_reports": reports,
        "summary": {
            "observation_ok": state.observation_ok,
            "worktree_count": wt_info["total_count"],
            "worktree_shown": len(worktrees),
            "worktree_prunable": wt_info["prunable_count"],
            "worktree_truncated": wt_info["truncated"],
            "branch_count": br_info["total_count"],
            "branch_shown": len(branches),
            "branch_truncated": br_info["truncated"],
            "dirty_files": len(state.changed_files) + len(state.untracked_files),
            "conflict_branch_count": len(conflict_branches),
            "conflict_branches": conflict_branches,
            "verify_freshness": verify["freshness"],
        },
    }


def _print_status(payload: dict[str, Any]) -> int:
    state = payload["state"]
    print(_c(f"REPO: {payload['repo_path']}", "1"))
    if not state["observation_ok"]:
        print(_c(f"  [OBSERVATION_FAILED] {state['observation_error']}", "31"))
        return 2

    branch_label = state["branch"] or "(detached HEAD)"
    dirty_label = (
        _c(f"{state['dirty_count']} dirty", "33")
        if state["is_dirty"]
        else _c("clean", "32")
    )
    print(
        f"  Branch: {_c(branch_label, '36')} @ {state['short_sha']}  "
        f"[{dirty_label}]  main: {payload['default_branch'] or '—'}"
    )
    if state["head_subject"]:
        print(
            f"  HEAD:  {state['head_subject']} "
            f"({state['head_author'] or '—'}, {_fmt_age(state['head_age_seconds'])} ago)"
        )

    # Verify stamp
    verify = payload["verify"]
    freshness = verify["freshness"]
    color_map = {
        "FRESH_PASS": "32",
        "FRESH_FAIL": "31",
        "STALE": "33",
        "UNVERIFIED": "90",
        "UNKNOWN": "31",
    }
    print(f"\n{_c('VERIFICATION', '1')}")
    print(f"  Status: {_c(freshness, color_map.get(freshness, '0'))} — {verify['reason']}")
    stamp = verify.get("stamp")
    if stamp:
        print(
            f"  Command: {stamp['command']}  "
            f"(exit={stamp['exit_code']}, {stamp['duration_seconds']}s, @ {stamp['short_sha']})"
        )

    # Dirty files (show up to 25 so the terminal is not flooded)
    dirty_all = [( "M", p) for p in state["changed_files"]] + [("?", p) for p in state["untracked_files"]]
    if dirty_all:
        print(f"\n{_c(f'UNCOMMITTED CHANGES ({len(dirty_all)})', '1')}")
        for marker, path in dirty_all[:25]:
            col = "33" if marker == "M" else "36"
            print(f"  {_c(marker, col)} {path}")
        if len(dirty_all) > 25:
            print(_c(f"  ... and {len(dirty_all) - 25} more files (use --json or devtruth ui)", "90"))
    if state["eol_only_files"]:
        print(_c(f"\n{len(state['eol_only_files'])} file(s) differ only in line endings (not counted as changes)", "90"))

    # Worktrees
    summary = payload["summary"]
    worktrees = payload["worktrees"]
    if len(worktrees) > 1 or summary["worktree_prunable"]:
        wt_note = f" ({summary['worktree_shown']}/{summary['worktree_count']} active"
        if summary["worktree_prunable"]:
            wt_note += f", {summary['worktree_prunable']} prunable"
        wt_note += ")"
        print(f"\n{_c('WORKTREES' + wt_note, '1')}")
        for wt in worktrees:
            ws = wt["state"]
            merge = wt.get("merge_vs_default") or {}
            outcome = merge.get("outcome", "—")
            m_color = {"NO_CONFLICT": "32", "CONFLICT": "31", "UNKNOWN": "33"}.get(outcome, "90")
            print(
                f"  {ws['branch'] or '(detached)':<28} {ws['short_sha']}  "
                f"dirty={ws['dirty_count']:<3} vs main: {_c(outcome, m_color)}  ({wt['path']})"
            )

    # Local branches and merge-tree conflicts
    branches = payload["branches"]
    if branches:
        br_hdr = f"LOCAL BRANCHES ({summary['branch_shown']}/{summary['branch_count']} newest, merge-tree vs main)"
        print(f"\n{_c(br_hdr, '1')}")
        for br in branches:
            merge = br.get("merge_vs_default") or {}
            outcome = merge.get("outcome", "—")
            m_color = {"NO_CONFLICT": "32", "CONFLICT": "31", "UNKNOWN": "33"}.get(outcome, "90")
            ab = f"+{br['ahead']}/-{br['behind']}" if not br["is_default"] else "default"
            print(
                f"  {br['name']:<28} {br['short_sha']}  {ab:<9} "
                f"{_c(outcome, m_color):<14} {_fmt_age(br['age_seconds']):>4}  {br['subject']}"
            )
            for cpath in merge.get("conflicted_paths") or []:
                print(f"      {_c('CONFLICT:', '31')} {cpath}")
        if summary["branch_truncated"]:
            print(_c("  (use --limit N or --all for more branches)", "90"))

    return 0


def _print_report_audit(result: dict[str, Any]) -> int:
    if not result.get("ok"):
        print(_c(f"ERROR: {result.get('error')}", "31"), file=sys.stderr)
        return 2

    verdict = result["verdict"]
    v_color = {
        "VERIFIED": "32",
        "VERIFIED_WITH_WARNINGS": "33",
        "CLAIM_MISMATCH": "31",
        "NO_CLAIMS_FOUND": "90",
    }.get(verdict, "0")

    print(_c(f"REPORT: {result['report_path']}", "1"))
    print(format_config_source(result.get("config_source")))
    if result.get("branch"):
        print(f"Branch: {result['branch']} (from {result.get('branch_source', 'unknown')})")
    elif result.get("branch_source") == "unknown":
        print(_c("Branch: BRANCH_UNKNOWN (scope is unreliable)", "33"))
    print(f"Comparison scope: {result['comparison_scope']}")
    print(f"VERDICT: {_c(verdict, v_color)}\n")
    for w in result.get("warnings") or []:
        print(_c(f"  [WARN] {w}", "33"))
    if result.get("warnings"):
        print()

    if result["commits"]:
        print(_c("COMMITS FROM THE REPORT", "1"))
        for c in result["commits"]:
            if not c["exists"]:
                print(f"  {_c('[FAIL]', '31')} {c['claimed']} — DOES NOT EXIST in this repo")
            elif c["on_head"]:
                print(
                    f"  {_c('[OK]  ', '32')} {c['claimed']} — on HEAD "
                    f"({len(c['files'])} files: {c['subject'] or '—'})"
                )
            elif c.get("transfer_match") == "patch":
                target = c.get("transferred_as") or "HEAD"
                print(
                    f"  {_c('[OK]  ', '32')} {c['claimed']} — transferred as {target} "
                    f"({c['subject'] or '—'})"
                )
            elif c.get("transfer_match") == "subject":
                target = c.get("transferred_as") or "HEAD"
                print(
                    f"  {_c('[LIKELY]', '33')} {c['claimed']} — likely transferred as {target} "
                    f"(same subject, patch differs: {c['subject'] or '—'})"
                )
            else:
                print(
                    f"  {_c('[WARN]', '33')} {c['claimed']} — exists, but is NOT on the current HEAD "
                    f"({c['subject'] or '—'})"
                )
        print()

    if result["files_verified"]:
        print(_c("FILES CONFIRMED IN GIT", "1"))
        for item in result["files_verified"]:
            suffix = f" (→ {item['matched_path']})" if item["match"] == "suffix" else ""
            print(f"  {_c('[OK]  ', '32')} {item['claimed']}{suffix}")
        print()

    if result["files_not_touched"]:
        print(_c("MENTIONED FILES NOT CHANGED IN SCOPE", "1"))
        for item in result["files_not_touched"]:
            if item["exists_in_repo"]:
                print(f"  {_c('[INFO]', '33')} {item['claimed']} (exists in the repo, but was not touched)")
            else:
                print(f"  {_c('[FAIL]', '31')} {item['claimed']} (DOES NOT EXIST in the repo!)")
        print()

    if result["unreported_changes"]:
        print(_c("UNREPORTED CHANGES (changed in Git, the agent did not mention them)", "1"))
        for path in result["unreported_changes"]:
            print(f"  {_c('[WARN]', '33')} {path}")
        print()

    action_items = result.get("action_items") or []
    if action_items:
        print(_c("HOW TO FIX", "1"))
        for item in action_items:
            print(f"  - {item}")
        print()

    return 1 if verdict == "CLAIM_MISMATCH" else 0


def _print_gate(gate: dict[str, Any]) -> int:
    v_color = {
        "READY": "32",
        "TRANSFERRED": "34",
        "PARTIALLY_TRANSFERRED": "33",
        "READY_WITH_NOTES": "33",
        "NOT_READY": "31",
    }.get(gate["verdict"], "0")
    key = f"[{gate['task_key']}] " if gate.get("task_key") else ""
    print(_c(f"GATE: {key}{gate['branch']} @ {gate['head_sha']}", "1"))
    print(f"VERDICT: {_c(gate['verdict'], v_color)}  (base: {gate.get('base_ref') or '—'})")
    print(f"{format_config_source(gate.get('config_source'))}\n")
    s_color = {"pass": "32", "warn": "33", "fail": "31"}
    s_label = {"pass": "[PASS]", "warn": "[WARN]", "fail": "[FAIL]"}
    for c in gate["checks"]:
        badge = _c(s_label.get(c["status"], c["status"].upper()), s_color.get(c["status"], "0"))
        print(f"  ({c['id']}) {badge} {c['name']:<12} {c['detail']}")
        for f in (c.get("findings") or [])[:5]:
            if "file" in f:
                loc = f"{f['file']}:{f['line']}" if f.get("line") else f["file"]
                print(f"        - [{f['severity'].upper()}] {f['id']} @ {loc}: {f['message']}")
            else:
                print(f"        - [{f['severity'].upper()}] {f.get('sha', '')} {f.get('rule', '')}: {f['message']}")
        for uc in (c.get("untransferred_commits") or [])[:10]:
            tag = "LIKELY" if uc["status"] == "likely_transferred" else "PENDING"
            extra = f" (subject matches {uc['likely_as']})" if uc.get("likely_as") else ""
            print(f"        - [{tag}] {uc['sha']} {uc['subject']}{extra}")
        for nf in (c.get("new_failures") or [])[:5]:
            print(f"        - NEW FAIL: {nf}")
        for kf in (c.get("known_failures") or [])[:5]:
            print(f"        - KNOWN FAIL: {kf}")
        for ai in (c.get("action_items") or [])[:3]:
            print(f"        - {ai}")
    if gate.get("notes"):
        print()
        for n in gate["notes"]:
            print(_c(f"  Note: {n}", "33"))
    print(f"\n  {_c(gate['note'], '90')}")
    return int(gate["exit_code"])


def _print_gate_all(payload: dict[str, Any]) -> int:
    rows = payload["rows"]
    checked, total = payload["branches_checked"], payload["branches_total"]
    limit_note = f"Checked only the {checked} most recent of {total} branches." if checked < total else ""
    if not rows:
        print(format_config_source(payload.get("config_source")))
        print("No active task branches found.")
        if limit_note:
            print(_c(limit_note, "33"))
        return 0
    v_color = {
        "READY": "32",
        "TRANSFERRED": "34",
        "PARTIALLY_TRANSFERRED": "33",
        "READY_WITH_NOTES": "33",
        "NOT_READY": "31",
    }
    print(format_config_source(payload.get("config_source")))
    print(_c(f"{'TASK':<8} {'BRANCH':<36} {'VERDICT':<22} REASON", "1"))
    for r in rows:
        v = _c(f"{r['verdict']:<22}", v_color.get(r["verdict"], "0"))
        print(f"{r['task_key']:<8} {r['branch']:<36} {v} {r['primary_reason']}")
    if limit_note:
        print(_c(f"\n{limit_note}", "33"))
    return int(payload["worst_exit_code"])


def _print_brief(brief: dict[str, Any]) -> int:
    counts = brief["counts"]
    print(_c(f"DEVTRUTH OVERVIEW: {brief['repo_path']}", "1"))
    print(f"  {format_config_source(brief.get('config_source'))}")
    print(
        f"  Active items: {counts['total']}  |  "
        f"{_c(str(counts['needs_attention']) + ' need attention', '31')}  |  "
        f"{_c(str(counts['ready_for_review']) + ' ready for review', '32')}  |  "
        f"{_c(str(counts['in_progress']) + ' in progress', '33')}  |  "
        f"{_c(str(counts.get('transferred', 0)) + ' transferred', '34')}  |  "
        f"{_c(str(counts.get('merged', 0)) + ' merged', '34')}\n"
    )
    if counts.get("transferred_hidden"):
        print(_c(f"  ({counts['transferred_hidden']} transferred item(s) hidden)\n", "90"))
    state_colors = {
        "NEEDS_ATTENTION": "31",
        "READY_FOR_REVIEW": "32",
        "IN_PROGRESS": "33",
        "IDLE": "90",
        "TRANSFERRED": "34",
        "MERGED": "34",
        "LONG_LIVED": "90",
    }
    for it in brief["items"]:
        key = f"[{it['task_key']}] " if it["task_key"] else ""
        st = _c(it["state"], state_colors.get(it["state"], "0"))
        print(f"{_c(key + it['title'], '1')}  ({st}, {_fmt_age(it['age_seconds'])} ago)")
        print(f"  Branch:    {it['branch']} @ {it['head_sha']}" + (f"  | worktree: {it['worktree_path']}" if it["worktree_path"] else ""))
        if it.get("live_agents"):
            print("  Agents:    " + ", ".join(f"{a['agent']} {a['address']} ({a['status']})" for a in it["live_agents"]))
        rk = it.get("risk") or {}
        if rk.get("level") == "high":
            print("  Risk:      " + _c("RISKY", "31") + " - " + "; ".join(rk["reasons"]))
        ch = it.get("review_chain") or {}
        qrevs = ch.get("qualified_reviews") or []
        rev_parts: list[str] = []
        if ch.get("steps"):
            rev_parts.extend(("✓ " if st["done"] else "✗ ") + st["reviewer"] for st in ch["steps"])
        for qr in qrevs:
            lbl = qr.get("agent") or qr["path"]
            fd = qr.get("findings")
            if fd and "critical" in fd:
                lbl += f" ({fd['critical']}C/{fd['important']}I/{fd['minor']}M)"
            if qr.get("covers_head") is False:
                lbl += " [stale]"
            if not any((qr.get("agent") or "").lower() == s["reviewer"].lower() and s["done"] for s in ch.get("steps", [])):
                rev_parts.append("✓ " + lbl)
        if rev_parts:
            print("  Reviews:   " + "  ".join(rev_parts))
        tr = it.get("transfer") or {}
        t_state = tr.get("state", "none")
        if t_state != "none":
            t_label = {
                "transferred": "transferred",
                "likely_transferred": "likely transferred (subject match)",
                "partial": "partial transfer",
                "pending": "pending transfer",
            }.get(t_state, t_state)
            print(
                f"  Transfer:  {t_label} → {tr.get('integration_ref') or '—'} "
                f"(transferred={tr.get('transferred', 0)}, likely={tr.get('likely', 0)}, pending={tr.get('pending', 0)})"
            )
        if it.get("implementer_check"):
            print("  Note:      " + _c(it["implementer_check"]["message"], "33"))
        te = it.get("test_evidence") or {}
        if te.get("sources"):
            s0 = te["sources"][0]
            known_f = te.get("known_failed", s0.get("known_failed", 0))
            new_f = te.get("new_failed", s0.get("new_failed", s0["failed"]))
            ftxt = f"{known_f} known, {new_f} new failed" if known_f else f"{s0['failed']} failed"
            print(f"  Tests:     {te['level']}: {s0['total']} {s0['unit']}, {ftxt} ({s0['path']}); not re-run")
        df_sum = it.get("diff_findings_summary") or {}
        if df_sum.get("block") or df_sum.get("warn"):
            print(
                f"  DiffRules: "
                + _c(f"{df_sum.get('block', 0)} block", "31" if df_sum.get("block") else "90")
                + f", {df_sum.get('warn', 0)} warn, {df_sum.get('info', 0)} info"
            )
        cf_sum = it.get("commit_findings_summary") or {}
        if cf_sum.get("block") or cf_sum.get("warn"):
            print(
                f"  Commits:   "
                + _c(f"{cf_sum.get('block', 0)} block", "31" if cf_sum.get("block") else "90")
                + f", {cf_sum.get('warn', 0)} warn"
            )
        ok_f = it.get("owned_key_findings") or []
        if ok_f:
            ok_b = sum(1 for f in ok_f if f.get("severity") == "block")
            print(f"  OwnedKeys: {ok_b} block, {len(ok_f) - ok_b} warn")
        if it["task_file"]:
            print(f"  Task:      {it['task_file']}")
        g = it["git"]
        merge_out = (g.get("merge_vs_default") or {}).get("outcome", "—")
        print(
            f"  Git:       {g['commit_count']} commit(s), {g['files_count']} files "
            f"(+{g['insertions']}/-{g['deletions']}), dirty={g['dirty_count']}, merge={merge_out}"
        )
        if it["report"]:
            rep = it["report"]
            who = " / ".join(x for x in (rep.get("agent"), rep.get("model")) if x) or "—"
            cc = it["cross_check"] or {}
            print(f"  Report:    {rep['path']} ({who})  | cross-check: {cc.get('status', '—')}")
        else:
            print("  Report:    —")
        print(f"  Summary:   {_c(it['developer_summary'], '36')}\n")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="devtruth",
        description="Deterministic check of the real Git state versus the claims of AI agents.",
    )
    from devtruth import __version__

    parser.add_argument("--version", action="version", version=f"devtruth {__version__}")
    sub = parser.add_subparsers(dest="command", required=False)

    p_brief = sub.add_parser(
        "brief", help="Unified overview per task: Task + Git + Worktree + Report."
    )
    p_brief.add_argument("--repo", default=".", help="Path to the Git repository (default: .)")
    p_brief.add_argument("--limit", type=int, default=12, help="Number of newest items (default: 12).")
    p_brief.add_argument("--hide-transferred", action="store_true", help="Hide items whose commits are all transferred.")
    p_brief.add_argument("--json", action="store_true", help="Print strict JSON.")

    p_ev = sub.add_parser(
        "evidence", help="Evidence packet for one branch (plain text: facts + task + report)."
    )
    p_ev.add_argument("branch", help="Name of the local branch (e.g. feature/login-form).")
    p_ev.add_argument("--repo", default=".", help="Path to the Git repository (default: .)")
    p_ev.add_argument("--out", default=None, help="Write to a file instead of stdout.")

    p_init = sub.add_parser(
        "init", help="Inspect the project and propose `.devtruth/config.json` (writes nothing without --write)."
    )
    p_init.add_argument("--repo", default=".", help="Path to the Git repository (default: .)")
    p_init.add_argument("--write", action="store_true", help="Write the proposal to .devtruth/config.json.")
    p_init.add_argument("--force", action="store_true", help="Overwrite an existing config.json.")
    p_init.add_argument("--suggest", action="store_true", help="Print text you can add to CLAUDE.md/AGENTS.md for your agents.")

    p_sum = sub.add_parser(
        "summarize", help="Summary for the developer: evidence packet -> chosen model -> summary check."
    )
    p_sum.add_argument("branch", help="Name of the local branch.")
    p_sum.add_argument("--model", required=True, help="`claude`, `codex`, `claude:model-name` or a custom one from models.json.")
    p_sum.add_argument("--repo", default=".", help="Path to the Git repository (default: .)")
    p_sum.add_argument("--timeout", type=int, default=240, help="Model timeout in seconds (default: 240).")
    p_sum.add_argument("--dry-run", action="store_true", help="Do not call the model; print the command and the packet size.")
    p_sum.add_argument("--json", action="store_true", help="Print strict JSON.")

    p_prove = sub.add_parser(
        "prove", help="Run the tests at the branch base and head, then compare per test (executes code!)."
    )
    p_prove.add_argument("branch", help="Name of the local branch.")
    p_prove.add_argument("--repo", default=".", help="Path to the Git repository (default: .)")
    p_prove.add_argument("--cmd", default=None, help="Test command containing {junit}; default: prove_cmd from the config.")
    p_prove.add_argument("--timeout", type=int, default=None, help="Timeout per run in seconds (default: prove_timeout).")
    p_prove.add_argument("--yes", action="store_true", help="Do not ask for confirmation.")
    p_prove.add_argument("--json", action="store_true", help="Print strict JSON.")

    p_models = sub.add_parser("models", help="List the models that `summarize` can call.")
    p_models.add_argument("--repo", default=".", help="Path to the Git repository (default: .)")

    p_status = sub.add_parser("status", help="State of the repo, worktrees, branches, conflicts and stamp.")
    p_status.add_argument("--repo", default=".", help="Path to the Git repository (default: .)")
    p_status.add_argument("--limit", type=int, default=15, help="How many of the newest branches/worktrees to check (default: 15).")
    p_status.add_argument("--all", action="store_true", help="Check all branches and worktrees (slower on large repos).")
    p_status.add_argument("--json", action="store_true", help="Print strict JSON.")

    p_report = sub.add_parser(
        "check-report", help="Mechanically check a Markdown report against Git."
    )
    p_report.add_argument("report", help="Path to the Markdown report.")
    p_report.add_argument("--repo", default=".", help="Path to the Git repository (default: .)")
    p_report.add_argument(
        "--base", default=None, help="Optional base branch/ref for the diff comparison (e.g. main)."
    )
    p_report.add_argument(
        "--branch", default=None, help="Optional branch the report belongs to (overrides auto-detection)."
    )
    p_report.add_argument(
        "--exit-code",
        action="store_true",
        help="Exit 0 only for VERIFIED or VERIFIED_WITH_WARNINGS (with a known branch); otherwise exit 1.",
    )
    p_report.add_argument("--json", action="store_true", help="Print strict JSON.")

    p_gate = sub.add_parser(
        "gate", help="Pre-transfer gate for a task key or branch: READY / TRANSFERRED / PARTIALLY_TRANSFERRED / READY_WITH_NOTES / NOT_READY."
    )
    p_gate.add_argument("target", nargs="?", default=None, help="Task key (e.g. T-547) or local branch name.")
    p_gate.add_argument("--all", action="store_true", help="Check all active branches (with a task, report or worktree) in one table.")
    p_gate.add_argument("--limit", type=int, default=None,
                        help="With --all, check the N most recent branches (default: all up to 60, otherwise 30).")
    p_gate.add_argument("--include-transferred", action="store_true", help="With --all, also list TRANSFERRED branches.")
    p_gate.add_argument("--repo", default=".", help="Path to the Git repository (default: .)")
    p_gate.add_argument("--json", action="store_true", help="Print strict JSON.")

    p_rb = sub.add_parser(
        "review-brief", help="Plain-text briefing packet for an independent reviewer (no model)."
    )
    p_rb.add_argument("target", help="Task key (e.g. T-548) or local branch name.")
    p_rb.add_argument("--repo", default=".", help="Path to the Git repository (default: .)")
    p_rb.add_argument("--out", default=None, help="Write to a file instead of stdout.")

    p_verify = sub.add_parser(
        "verify", help="Run a verification command and record a deterministic stamp for HEAD."
    )
    p_verify.add_argument("--cmd", required=True, help='Verification command (e.g. "pytest -q").')
    p_verify.add_argument("--repo", default=".", help="Path to the Git repository (default: .)")
    p_verify.add_argument("--timeout", type=int, default=600, help="Timeout in seconds (default: 600).")
    p_verify.add_argument("--json", action="store_true", help="Print strict JSON.")

    p_ui = sub.add_parser("ui", help="Start a light local Web GUI in the browser (read-only).")
    p_ui.add_argument("--repo", default=".", help="Path to the Git repository (default: .)")
    p_ui.add_argument("--port", type=int, default=8765, help="Port on 127.0.0.1 (default: 8765).")
    p_ui.add_argument("--no-browser", action="store_true", help="Do not open the browser automatically.")

    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        # Windows uses an old code page when the output goes to a file or a pipe; a letter it lacks would end the program
        if os.name == "nt" and isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    if args.command is None:  # `devtruth` without a command: open the web page for the project you are in
        args = build_parser().parse_args(["ui"])
    repo = given = Path(args.repo).resolve()
    if args.command != "models":  # an empty overview of an ordinary folder would read as "all is well"
        ok, _, _ = run_git(repo, ["rev-parse", "--git-dir"])
        if not ok:
            print(f"ERROR: {repo} is not a Git repository (use --repo, or run inside a project).", file=sys.stderr)
            return 2
        # from a subfolder the project's config, reports and test traces are at its root
        ok, top, _ = run_git(repo, ["rev-parse", "--show-toplevel"], exact_names=True)
        if ok and top.strip():
            repo = Path(top.removesuffix("\n"))

    if args.command == "brief":
        hide = True if args.hide_transferred else None
        brief = collect_work_items(repo, limit=args.limit, hide_transferred=hide)
        if args.json:
            print(json.dumps(brief, indent=2, ensure_ascii=False))
            return 0
        return _print_brief(brief)

    if args.command == "evidence":
        from devtruth.evidence import build_evidence

        try:
            text = build_evidence(repo, args.branch)
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        if args.out:
            Path(args.out).write_text(text, encoding="utf-8")
            print(f"Written: {args.out} ({len(text)} characters)")
        else:
            print(text)
        return 0

    if args.command == "init":
        from devtruth.config import agent_snippet, detect_config

        cfg, notes = detect_config(repo)
        print(json.dumps(cfg, indent=2, ensure_ascii=False))
        for note in notes:
            print(f"  ! {note}", file=sys.stderr)
        if args.suggest:
            print("\n--- proposal for CLAUDE.md / AGENTS.md (not written automatically) ---\n" + agent_snippet(cfg))
        if args.write:
            target = repo / ".devtruth" / "config.json"
            if target.exists() and not args.force:
                print(f"ERROR: {target} already exists (use --force to overwrite).", file=sys.stderr)
                return 2
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            print(f"Written: {target}", file=sys.stderr)
        return 0

    if args.command == "prove":
        from devtruth.config import load_config
        from devtruth.prove import head_outcome, prove

        try:
            command = args.cmd or load_config(repo).prove_cmd
            if not args.yes:
                print(f"This will EXECUTE the test command twice (base and head of `{args.branch}`), not isolated:\n"
                      f"  {command}")
                if input("Continue? [y/N] ").strip().lower() not in ("y", "yes"):
                    print("Cancelled.")
                    return 1
            proof = prove(repo, args.branch, cmd=args.cmd, timeout=args.timeout)
        except (ValueError, RuntimeError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(proof, indent=2, ensure_ascii=False))
        else:
            c = proof["counts"]
            print(f"PROOF for {proof['branch']}: base {proof['base_sha'][:8]} ({proof['base']['tests']} tests, "
                  f"{proof['base']['failed']} failed, {proof['base']['seconds']}s) -> head {proof['head_sha'][:8]} "
                  f"({proof['head']['tests']} tests, {proof['head']['failed']} failed, {proof['head']['seconds']}s)")
            print(f"  {format_config_source(proof.get('config_source'))}")
            print(f"  fixed (failed at base, pass now): {c['fixed']}   broken (passed at base, fail now): {c['broken']}")
            print(f"  still failing: {c['still_failing']}   new passing: {c['new_passing']}   new failing: {c['new_failing']}   removed: {c['removed']}")
            for key in ("fixed", "broken", "still_failing", "new_failing"):
                for cid in proof["comparison"][key][:5]:
                    print(f"    {key}: {cid}")
            for note in proof["notes"]:
                print(f"  ! {note}")
            for label in ("base", "head"):
                for sample in proof[label].get("failure_samples", [])[:2]:
                    print(f"  {label} failure: {sample[:220]}")
                if proof[label]["tests"] == 0 and proof[label]["output_tail"]:
                    print(f"  --- {label} output (tail) ---\n" + proof[label]["output_tail"][-800:])
            print("  (not isolated; run on this machine)")
        if head_outcome(proof) == "unknown" and not args.json:
            print(f"  ! The head run gave no usable result (exit {proof['head']['exit_code']}); this is not a pass.")
        return 0 if head_outcome(proof) == "pass" else 1

    if args.command == "models":
        from devtruth.summarize import available_models, is_installed

        for m in available_models(repo):
            mark = "installed" if is_installed(m) else "NOT installed"
            print(f"{m.name:10} {mark:16} [{m.source}] {' '.join(m.argv)}  {m.note}")
        return 0

    if args.command == "summarize":
        from devtruth.evidence import build_evidence
        from devtruth.summarize import resolve_model, summarize

        try:
            if args.dry_run:
                from devtruth.config import load_config

                cfg = load_config(repo)
                _, argv = resolve_model(repo, args.model)
                package = build_evidence(repo, args.branch)
                print(f"{format_config_source(cfg.source)}\nCommand: {' '.join(argv)}\nPacket: {len(package)} characters, goes to stdin (nothing is sent in a dry run).")
                return 0
            result = summarize(repo, args.branch, args.model, timeout=args.timeout)
        except (ValueError, RuntimeError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(result, indent=2, ensure_ascii=False))
        else:
            print(format_config_source(result.get("config_source")))
            print(result["summary"])
            print("\n--- SUMMARY CHECK (mechanical, devtruth) ---")
            if result["problems"]:
                for pr in result["problems"]:
                    print(f"  ! {pr}")
            else:
                print("  OK: all [F<n>] labels exist, no invented files or commits.")
        return 1 if result["problems"] else 0

    if args.command == "status":
        limit = None if args.all else args.limit
        payload = collect_status_payload(repo, limit=limit)
        if args.json:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
            return 0 if payload["state"]["observation_ok"] else 2
        return _print_status(payload)

    if args.command == "gate":
        from devtruth.gate import evaluate_gate, evaluate_gate_all

        if args.all:
            payload = evaluate_gate_all(repo, include_transferred=args.include_transferred, limit=args.limit)
            if args.json:
                print(json.dumps(payload, indent=2, ensure_ascii=False))
                return int(payload["worst_exit_code"])
            return _print_gate_all(payload)
        if not args.target:
            print("ERROR: pass a task key / branch name, or use --all.", file=sys.stderr)
            return 2
        try:
            gate = evaluate_gate(repo, args.target)
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(gate, indent=2, ensure_ascii=False))
            return int(gate["exit_code"])
        return _print_gate(gate)

    if args.command == "review-brief":
        from devtruth.review_brief import build_review_brief

        try:
            text = build_review_brief(repo, args.target)
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        if args.out:
            Path(args.out).write_text(text, encoding="utf-8")
            print(f"Written: {args.out} ({len(text)} characters)")
        else:
            print(text)
        return 0

    if args.command == "check-report":
        report = Path(args.report)
        if not (repo / report).is_file() and (given / report).is_file():
            report = given / report
        result = audit_report(repo, report, base_ref=args.base, branch=args.branch)
        if args.json:
            print(json.dumps(result, indent=2, ensure_ascii=False))
        else:
            _print_report_audit(result)
        if not result.get("ok"):
            return 2
        if args.exit_code:
            ok_verdict = result.get("verdict") in ("VERIFIED", "VERIFIED_WITH_WARNINGS")
            has_branch = result.get("branch") is not None
            return 0 if (ok_verdict and has_branch) else 1
        return 0 if result.get("verdict") != "CLAIM_MISMATCH" else 1

    if args.command == "verify":
        stamp = run_verify_and_stamp(repo, command=args.cmd, timeout=args.timeout, cwd=given)
        if args.json:
            print(json.dumps(stamp, indent=2, ensure_ascii=False))
        else:
            badge = _c("PASS", "32") if stamp["passed"] else _c("FAIL", "31")
            print(
                f"VERIFY [{badge}] exit={stamp['exit_code']} ({stamp['duration_seconds']}s) "
                f"@ {stamp['short_sha']}"
            )
            if stamp["tree_mutated_during_run"]:
                print(_c("WARNING: the working tree changed while the command was running!", "33"))
            if stamp["output_tail"]:
                print("\n--- output (tail) ---")
                print(stamp["output_tail"][-1200:])
        return 0 if stamp["passed"] else 1

    if args.command == "ui":
        from devtruth.web_ui import serve_ui

        return serve_ui(repo, port=args.port, open_browser=not args.no_browser)

    return 2
