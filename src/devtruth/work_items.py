"""Unified overview of work per task/branch (`WorkItem`).

Deterministically combines four real sources, with no database and no LLM:
1. Tasks from files (`docs/agent-tasks/*.md`),
2. The real Git state of the branch and worktree (commits, `+ins/-del` diff, dirty files, `merge-tree`),
3. The agents' reports (`agent_reports/*.md`),
4. The verification stamp (`verify_stamp`) for that worktree.

From those facts it builds a clear, checkable picture for the developer: what was actually
done, whether the report matches Git, and what is still missing before the merge.
"""

from __future__ import annotations

import fnmatch
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from devtruth.git_truth import (
    TransferCache,
    branch_transfer_status,
    detect_default_branch,
    is_branch_ref,
    list_local_branches,
    list_worktrees,
    run_git,
)
from devtruth.herdr import assign_to_worktrees, live_terminals
from devtruth.commit_rules import scan_branch_commit_rules, summarize_findings as summarize_commit_findings
from devtruth.config import ProjectConfig, branch_hint_re, load_config, matches_any_glob
from devtruth.diff_rules import scan_diff_rules, summarize_diff_findings
from devtruth.owned_keys import scan_owned_key_files
from devtruth.report_audit import (
    extract_claimed_commits,
    extract_claimed_folders,
    extract_claimed_paths,
    is_review_report,
    path_covered_by_folders,
    review_name_re,
)
from devtruth.prove import head_outcome, read_proof
from devtruth.test_evidence import _RENAME_BRACES_RE, changed_test_files, collect_test_evidence, extract_test_claims, judge_test_claims
from devtruth.verify_stamp import read_verify_stamp


def _branch_hint_re(cfg: ProjectConfig) -> re.Pattern[str]:
    """Regex for text like "Branch `feature/x`"; the leading words come from `branch_hint_words`."""
    return branch_hint_re(cfg.branch_hint_words)


_FM_LINE_RE = re.compile(r"^([a-z_]+):\s*(.+)$", re.IGNORECASE)


def _slug(branch_name: str) -> str:
    """`feature/login-form` -> `login-form`."""
    return branch_name.split("/")[-1].lower()


def _strip_inline_comment(value: str) -> str:
    """Remove a YAML comment (` # ...`) from the end of a value that is not quoted."""
    value = value.strip()
    if value[:1] in ("'", '"'):
        return value
    cut = re.search(r"\s#", value)
    return (value[: cut.start()] if cut else value).strip()


def _parse_front_matter_simple(text: str) -> dict[str, Any]:
    """Light parsing of simple YAML front matter without external libraries."""
    if not text.startswith("---"):
        return {}
    lines = text.splitlines()
    end_idx = None
    for i in range(1, min(len(lines), 40)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx is None:
        return {}

    data: dict[str, Any] = {}
    current_list_key: str | None = None
    for raw in lines[1:end_idx]:
        stripped = raw.strip()
        if not stripped:
            continue
        if stripped.startswith("- ") and current_list_key:
            data.setdefault(current_list_key, []).append(stripped[2:].strip().strip("'\""))
            continue
        m = _FM_LINE_RE.match(stripped)
        if m:
            key = m.group(1).lower()
            val = _strip_inline_comment(m.group(2)).strip("'\"")
            if val == "" or val == "[]":
                data[key] = []
                current_list_key = key
            else:
                data[key] = val
                current_list_key = None
    return data


def _extract_h1(text: str) -> str | None:
    for line in text.splitlines()[:45]:
        s = line.strip()
        if s.startswith("# "):
            return s[2:].strip()
    return None


def _own_file(root: Path, path: Path, only: set[str]) -> bool:
    """`path` is one of `only` and really lies in `root`: a link on a branch must not make us read elsewhere."""
    try:
        return path.relative_to(root).as_posix() in only and path.resolve().is_relative_to(root.resolve())
    except (OSError, ValueError):
        return False


def _glob_files(repo_path: Path, patterns: list[str]) -> dict[Path, float]:
    found: dict[Path, float] = {}
    for pattern in patterns:
        for p in repo_path.glob(pattern):
            if p.is_file():
                try:
                    found[p] = p.stat().st_mtime
                except OSError:
                    continue
    return found


def _scan_task_files(repo_path: Path, cfg: ProjectConfig, limit: int | None = None,
                     only: set[str] | None = None) -> list[dict[str, Any]]:
    """Read the newer task files according to `task_globs`."""
    key_re = cfg.key_re
    impl_re = re.compile(cfg.implementer_pattern, re.MULTILINE | re.IGNORECASE)
    files = [(m, p) for p, m in _glob_files(repo_path, cfg.task_globs).items()
             if only is None or _own_file(repo_path, p, only)]
    if not files:
        return []
    files.sort(key=lambda item: item[0], reverse=True)

    tasks: list[dict[str, Any]] = []
    for mtime, p in files[:limit]:
        try:
            text = p.read_text(encoding="utf-8", errors="replace")[:4000]
        except OSError:
            continue
        h1 = _extract_h1(text) or p.stem
        key_match = key_re.search(p.name) or key_re.search(h1)
        task_key = key_match.group(1).upper() if key_match else None
        fm = _parse_front_matter_simple(text)
        branch_match = _branch_hint_re(cfg).search(text)
        fm_branch = fm.get("branch") if isinstance(fm.get("branch"), str) else None
        branch_hint = fm_branch or (branch_match.group(1) if branch_match else None)
        if not task_key and isinstance(fm.get("task_id"), str):
            task_key = fm["task_id"].upper()
        impl_match = impl_re.search(text)
        implementer = (
            impl_match.group(1).strip()
            if impl_match and impl_match.groups()
            else (impl_match.group(0).strip() if impl_match else None)
        )
        tasks.append(
            {
                "path": p.relative_to(repo_path).as_posix(),
                "name": p.stem.lower(),
                "task_key": task_key,
                "title": h1,
                "branch_hint": branch_hint,
                "implementer": implementer,
                "mtime": mtime,
            }
        )
    return tasks


_WORK_STATUSES = ("completed", "partial", "blocked")


def _valid_work_status(value: Any) -> str | None:
    """Return `completed|partial|blocked`, or None if the value is none of them."""
    if isinstance(value, str) and value.strip().lower() in _WORK_STATUSES:
        return value.strip().lower()
    return None


def _extract_agents(fm: dict[str, Any]) -> tuple[str | None, list[str]]:
    """Extract raw `agent` string and normalized list of agent names from front matter."""
    raw = fm.get("agent")
    agents: list[str] = []
    raw_str: str | None = None
    if isinstance(raw, list):
        agents.extend(str(a).strip() for a in raw if str(a).strip())
        raw_str = ", ".join(agents) if agents else None
    elif isinstance(raw, str) and raw.strip():
        raw_str = raw.strip()
        agents.extend(part.strip() for part in raw_str.split(",") if part.strip())
    extra = fm.get("agents")
    if isinstance(extra, list):
        for item in extra:
            val = str(item).strip()
            if val and val not in agents:
                agents.append(val)
    elif isinstance(extra, str) and extra.strip():
        for part in extra.split(","):
            val = part.strip()
            if val and val not in agents:
                agents.append(val)
    if raw_str is None and agents:
        raw_str = ", ".join(agents)
    return raw_str, agents


def _extract_review_findings(text: str, pattern: re.Pattern[str]) -> dict[str, Any] | None:
    """Extract structured findings counts (critical/important/minor) from a review report."""
    m = pattern.search(text)
    if not m:
        return None
    gd = m.groupdict()
    if all(k in gd and gd[k] is not None and gd[k].isdigit() for k in ("critical", "important", "minor")):
        return {
            "critical": int(gd["critical"]),
            "important": int(gd["important"]),
            "minor": int(gd["minor"]),
            "text": m.group(0).strip(),
        }
    return {"text": m.group(0).strip()}


class _Report(dict):
    """A report whose costly claims are parsed when first asked for: most reports belong to no listed branch."""

    def __init__(self, values: dict[str, Any], lazy: dict[str, Callable[[], Any]]) -> None:
        super().__init__(values)
        self._lazy = lazy

    def __missing__(self, key: str) -> Any:
        value = self[key] = self._lazy[key]()
        return value

    def get(self, key: str, default: Any = None) -> Any:
        return self[key] if key in self or key in self._lazy else default


def _claim_readers(text: str, rel: str, repo_path: Path, cfg: ProjectConfig,
                   findings_re: re.Pattern[str] | None) -> dict[str, Callable[[], Any]]:
    return {
        "claimed_commits": lambda: extract_claimed_commits(text, repo_path),
        "claimed_paths": lambda: extract_claimed_paths(text, self_rel_path=rel),
        "claimed_folders": lambda: extract_claimed_folders(text),
        "test_claims": lambda: extract_test_claims(text, cfg.test_claim_patterns),
        "findings": lambda: _extract_review_findings(text, findings_re) if findings_re else None,
    }


def _scan_reports(repo_path: Path, cfg: ProjectConfig, limit: int | None = None,
                  only: set[str] | None = None) -> list[dict[str, Any]]:
    """Read the newer Markdown reports according to `report_globs` (task files are excluded)."""
    key_re = cfg.key_re
    review_word_re = review_name_re(cfg)
    findings_re = re.compile(cfg.review_findings_pattern, re.IGNORECASE)
    task_paths = set(_glob_files(repo_path, cfg.task_globs))
    files = [(m, p) for p, m in _glob_files(repo_path, cfg.report_globs).items()
             if p not in task_paths and (only is None or _own_file(repo_path, p, only))]
    if not files:
        return []
    files.sort(key=lambda item: item[0], reverse=True)

    reports: list[dict[str, Any]] = []
    for mtime, p in files[:limit]:
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rel = p.relative_to(repo_path).as_posix()
        fm = _parse_front_matter_simple(text)
        h1 = _extract_h1(text) or p.stem
        branch_match = _branch_hint_re(cfg).search(text[:3000])
        fm_branch = fm.get("branch") if isinstance(fm.get("branch"), str) else None
        branch_hint = fm_branch or (branch_match.group(1) if branch_match else None)
        agent_raw, agents = _extract_agents(fm)

        task_keys: list[str] = []
        fm_tasks = fm.get("tasks")
        if isinstance(fm_tasks, list):
            for item in fm_tasks:
                for m in key_re.finditer(str(item)):
                    k = m.group(1).upper()
                    if k not in task_keys:
                        task_keys.append(k)
        for m in key_re.finditer(h1 + " " + p.name):
            k = m.group(1).upper()
            if k not in task_keys:
                task_keys.append(k)

        is_review = (
            (isinstance(fm.get("report_type"), str) and fm["report_type"].strip().lower() == "review")
            or bool(review_word_re.search(p.stem))
            or bool(review_word_re.search(h1))
        )

        reports.append(
            _Report({
                "path": rel,
                "name": p.stem.lower(),
                "is_pr_draft": bool(cfg.pr_draft_prefix) and p.name.upper().startswith(cfg.pr_draft_prefix.upper()),
                "title": h1,
                "task_keys": task_keys,
                "branch_hint": branch_hint,
                "agent": agent_raw,
                "agents": agents,
                "report_type": fm.get("report_type") if isinstance(fm.get("report_type"), str) else None,
                "is_review": is_review,
                "model": fm.get("model") if isinstance(fm.get("model"), str) else None,
                "work_status": _valid_work_status(fm.get("work_status")),
                "work_status_raw": (
                    fm.get("work_status") if isinstance(fm.get("work_status"), str) else None
                ),
                "mtime": mtime,
            }, _claim_readers(text, rel, repo_path, cfg, findings_re if is_review else None))
        )
    return reports


def _branch_diff_summary(
    repo_path: Path,
    branch: str,
    base_ref: str | None,
) -> dict[str, Any]:
    """Compute the real scope of changes on the branch relative to the base branch (merge-base)."""
    if not base_ref or branch == base_ref:
        # For the main branch itself only look at the last commit
        ok_f, out_f, _ = run_git(
            repo_path, ["diff-tree", "--no-commit-id", "--name-only", "-r", "--root", branch]
        )
        files = [line.strip() for line in out_f.splitlines() if line.strip()] if ok_f else []
        return {
            "base_ref": base_ref,
            "default_ref": base_ref,
            "base_is_default": True,
            "base_is_branch": True,
            "ahead_of_default": 0,
            "base_known": True,
            "commit_count": 0,
            "files": files,
            "insertions": 0,
            "deletions": 0,
        }

    base, own_count, ahead_of_default, base_known = _detect_base(repo_path, branch, base_ref)
    base_is_branch = base_known and is_branch_ref(repo_path, base)
    ok_stat, out_stat, _ = run_git(repo_path, ["diff", "--numstat", f"{base}...{branch}"])
    files: list[str] = []
    insertions = 0
    deletions = 0
    if ok_stat and out_stat.strip():
        for line in out_stat.splitlines():
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            ins, dels, fpath = parts[0], parts[1], parts[2]
            if ins.isdigit():
                insertions += int(ins)
            if dels.isdigit():
                deletions += int(dels)
            files.append(fpath)

    return {
        "base_ref": base,
        "default_ref": base_ref,
        "base_is_default": base in (base_ref, f"origin/{base_ref}"),
        "base_is_branch": base_is_branch,
        "ahead_of_default": ahead_of_default,
        "base_known": base_known,
        "commit_count": own_count,
        "files": files,
        "insertions": insertions,
        "deletions": deletions,
    }


def _count_ahead(repo_path: Path, base: str, branch: str) -> int | None:
    ok, out, _ = run_git(repo_path, ["rev-list", "--count", f"{base}..{branch}"])
    return int(out.strip()) if ok and out.strip().isdigit() else None


_CREATED_FROM_RE = re.compile(r"^branch: Created from (\S+)$")


def _creation_base(repo_path: Path, branch: str) -> str | None:
    """Read from the reflog what the branch was really created from (`branch: Created from X`)."""
    ok, out, _ = run_git(repo_path, ["reflog", "show", "--format=%gs", branch])
    if not ok or not out.strip():
        return None
    m = _CREATED_FROM_RE.match(out.strip().splitlines()[-1].strip())
    if not m or m.group(1) == "HEAD":
        return None
    ref = m.group(1)
    ok_v, _, _ = run_git(repo_path, ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"])
    return ref if ok_v and ref != branch else None


def _detect_base(repo_path: Path, branch: str, default_ref: str) -> tuple[str, int, int, bool]:
    """Determine the branch base and how many commits are really its own work.

    The reliable source is the reflog (`Created from X`). Without it `origin/<main>` is used if
    it exists (otherwise the main branch), since nothing more precise can be claimed. Returns
    (base, commits_above_base, commits_above_main, base_confirmed_by_reflog).
    """
    ahead_default = _count_ahead(repo_path, default_ref, branch)
    base = _creation_base(repo_path, branch)
    known = base is not None
    if base is None:
        base = default_ref
        ok_o, _, _ = run_git(
            repo_path, ["rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{default_ref}"]
        )
        if ok_o:
            ahead_origin = _count_ahead(repo_path, f"origin/{default_ref}", branch)
            if ahead_origin is not None and (
                ahead_default is None or ahead_origin < ahead_default
            ):
                base = f"origin/{default_ref}"
    own = _count_ahead(repo_path, base, branch)
    if own is None:
        own = ahead_default or 0
    return base, own, ahead_default if ahead_default is not None else own, known


def _cross_check_report_on_branch(
    repo_path: Path,
    branch: str,
    report: dict[str, Any],
    branch_files: list[str],
    dirty_files: list[str],
    task_file: str | None = None,
    ignore_globs: list[str] | None = None,
    is_review: Callable[[str], bool] = lambda path: False,
) -> dict[str, Any]:
    """Check the commits and files from a report against a SPECIFIC branch (not the main checkout)."""
    commits_checked: list[dict[str, Any]] = []
    commit_touched: set[str] = set()

    for sha in report["claimed_commits"]:
        ok_type, type_out, _ = run_git(repo_path, ["cat-file", "-t", sha])
        if not ok_type or type_out.strip() != "commit":
            commits_checked.append({"claimed": sha, "exists": False, "on_branch": False})
            continue
        ok_anc, _, _ = run_git(repo_path, ["merge-base", "--is-ancestor", sha, branch])
        ok_files, files_out, _ = run_git(
            repo_path, ["diff-tree", "--no-commit-id", "--name-only", "-r", "--root", sha]
        )
        cfiles = [f.strip() for f in files_out.splitlines() if f.strip()] if ok_files else []
        if ok_anc:
            commit_touched.update(cfiles)
        commits_checked.append(
            {
                "claimed": sha,
                "exists": True,
                "on_branch": ok_anc,
                "files_count": len(cfiles),
            }
        )

    # What the branch itself changed, as `check-report` sees it. A listed commit that is already on the base adds
    # nothing; only a branch with no difference left (merged) is compared with the listed commits.
    own = {_RENAME_BRACES_RE.sub(r"\1", f).replace("//", "/").rsplit(" => ", 1)[-1] for f in branch_files}
    actual_set = (own or commit_touched) | set(dirty_files)
    actual_set.discard(report["path"])
    if task_file:
        actual_set.discard(task_file)

    matched_actual: set[str] = set()
    files_verified = 0
    for claimed in report["claimed_paths"]:
        if claimed in actual_set:
            matched_actual.add(claimed)
            files_verified += 1
        else:
            suffix_hits = [p for p in actual_set if p.endswith("/" + claimed)]
            if len(suffix_hits) == 1:
                matched_actual.add(suffix_hits[0])
                files_verified += 1

    claimed_folders = report.get("claimed_folders") or []
    for p in list(actual_set):
        if p not in matched_actual and path_covered_by_folders(p, claimed_folders):
            matched_actual.add(p)

    # If the agent gave no full paths, do not report everything as "unreported" when the file count is large;
    # but always show the exact number of files really changed on the branch.
    raw_unreported = sorted(actual_set - matched_actual) if report["claimed_paths"] else []
    ig_pats = ignore_globs or []
    unreported = [p for p in raw_unreported if not (matches_any_glob(p, ig_pats) or is_review(p))]
    unreported_ignored = len(raw_unreported) - len(unreported)

    missing_commits = [c for c in commits_checked if not c["exists"]]
    off_branch_commits = [c for c in commits_checked if c["exists"] and not c["on_branch"]]

    if missing_commits or off_branch_commits:
        status = "CLAIM_MISMATCH"
    elif commits_checked or files_verified:
        status = "VERIFIED_WITH_WARNINGS" if unreported else "VERIFIED"
    else:
        status = "UNCHECKED_CLAIMS"

    return {
        "status": status,
        "commits_claimed": len(commits_checked),
        "commits_on_branch": sum(1 for c in commits_checked if c["on_branch"]),
        "commits_missing": len(missing_commits),
        "commits_off_branch": len(off_branch_commits),
        "commits": commits_checked,
        "files_verified": files_verified,
        "files_compared": len(actual_set),  # the M in "does not mention N of M files"
        "unreported_count": len(unreported),
        "unreported_ignored": unreported_ignored,
        "unreported_sample": unreported[:8],
    }


def _review_covers_head(
    repo_path: Path,
    branch: str,
    claimed: list[str],
    head_equiv: str | None = None,
) -> bool | None:
    """True if the review mentions the latest commit of the branch (or its cherry-pick equivalent)."""
    if not claimed:
        return None
    ok, out, _ = run_git(repo_path, ["rev-parse", branch])
    head = out.strip() if ok else ""
    if not head:
        return None
    if any(head.startswith(c) for c in claimed):
        return True
    if head_equiv and any(head_equiv.startswith(c) or c.startswith(head_equiv) for c in claimed):
        return True
    return False


def _area_of(path: str) -> str:
    parts = path.split("/")
    return "/".join(parts[:2]) if len(parts) > 2 else parts[0]


def _assess_risk(item: dict[str, Any], peers: list[int], cfg: ProjectConfig) -> dict[str, Any]:
    """Risk from Git: size of the change (files, areas), sensitive paths and the configured threshold."""
    git = item["git"]
    files = git["files"]
    n = git["files_count"]
    areas = sorted({_area_of(f) for f in files})
    reasons: list[str] = []
    if git.get("long_lived") or git.get("merged") or git["commit_count"] == 0:
        return {"level": "n/a", "files": n, "areas": len(areas), "reasons": [], "rank_text": None}
    if cfg.risk_files_threshold is not None and n >= cfg.risk_files_threshold:
        reasons.append(f"{n} files (threshold {cfg.risk_files_threshold})")
    sensitive = [
        f
        for f in files
        if matches_any_glob(f, cfg.risk_paths) and not matches_any_glob(f, cfg.risk_exclude)
    ]
    if sensitive:
        reasons.append(f"touches sensitive paths ({len(sensitive)}), e.g. {sensitive[0]}")
    rank_text = None
    if len(peers) >= 3:
        smaller = sum(1 for x in peers if x < n)
        rank_text = f"larger than {smaller} of {len(peers)} tasks in the overview"
        if cfg.risk_files_threshold is None and len(peers) >= 5 and smaller >= int(0.8 * len(peers)):
            reasons.append(f"among the largest changes ({rank_text})")
            rank_text = None  # said in the reason; a separate copy would repeat it
    return {
        "level": "high" if reasons else "normal",
        "files": n,
        "areas": len(areas),
        "reasons": reasons,
        "rank_text": rank_text,
    }


def _assess_review_chain(item: dict[str, Any], cfg: ProjectConfig) -> dict[str, Any]:
    """Review chain for risky tasks: every required reviewer must have a report of type review."""
    reviews = item.get("reviews") or []
    qualified = [r for r in reviews if r.get("qualified", True)]
    pool = qualified if cfg.review_independent else reviews
    steps = []
    for name in cfg.review_chain:
        found = next(
            (r for r in pool if name.lower() in f"{r.get('agent') or ''} {r['path']}".lower()), None
        )
        steps.append(
            {
                "reviewer": name,
                "done": found is not None,
                "path": found["path"] if found else None,
                "covers_head": found.get("covers_head") if found else None,
                "findings": found.get("findings") if found else None,
            }
        )
    chain_lower = {name.lower() for name in cfg.review_chain}
    satisfied_by_other = [
        r["agent"] or r["path"]
        for r in qualified
        if not any(n in f"{r.get('agent') or ''} {r['path']}".lower() for n in chain_lower)
    ]
    required = bool(cfg.review_chain) and (item.get("risk") or {}).get("level") == "high"
    missing = [s["reviewer"] for s in steps if not s["done"]]
    return {
        "required": required,
        "steps": steps,
        "missing": missing if required else [],
        "any_done": bool(qualified),
        "qualified_reviews": [
            {
                "agent": r.get("agent"),
                "path": r["path"],
                "covers_head": r.get("covers_head"),
                "findings": r.get("findings"),
            }
            for r in qualified
        ],
        "satisfied_by_other": satisfied_by_other,
    }


def _short_ref(ref: str | None) -> str:
    """Shorten a bare SHA (40+ hex) to 8 characters; branch names stay untouched."""
    if ref and re.fullmatch(r"[0-9a-f]{40,64}", ref):
        return ref[:8]
    return ref or "—"


def _build_developer_summary(item: dict[str, Any]) -> tuple[str, str]:
    """Deterministically assemble the state and 1-2 clear sentences for the developer."""
    git = item["git"]
    report = item["report"]
    cross = item["cross_check"]
    verify = item["verify"]
    merge_outcome = (git.get("merge_vs_default") or {}).get("outcome")

    issues: list[str] = []
    facts: list[str] = []

    if git["commit_count"] > 0:
        facts.append(
            f"{git['commit_count']} commit(s) above {_short_ref(git['base_ref'])}, {len(git['files'])} files "
            f"(+{git['insertions']}/-{git['deletions']})"
        )
    if (
        not git.get("base_is_default", True)
        and not (git.get("base_known", False) and git.get("base_is_branch", False))
        and git.get("ahead_of_default", 0) > git["commit_count"]
    ):
        facts.append(
            f"the branch forks from `{_short_ref(git['base_ref'])}`, not from `{git['default_ref']}` "
            f"({git['ahead_of_default']} commit(s) above {git['default_ref']} are not its own work)"
        )
    transfer = item.get("transfer") or {}
    t_state = transfer.get("state", "none")
    if t_state == "transferred":
        facts.append(
            f"transferred to `{transfer.get('integration_ref')}` ({transfer.get('transferred', 0)} commit(s) matched by patch)"
        )
    elif t_state == "likely_transferred":
        facts.append(
            f"likely transferred to `{transfer.get('integration_ref')}` ({transfer.get('likely', 0)} commit(s) matched by subject only)"
        )
    elif t_state == "partial":
        facts.append(
            f"partially transferred to `{transfer.get('integration_ref')}` "
            f"({transfer.get('transferred', 0)} transferred, {transfer.get('likely', 0)} likely, {transfer.get('pending', 0)} pending)"
        )
    elif t_state == "pending":
        facts.append(
            f"transfer pending to `{transfer.get('integration_ref')}` ({transfer.get('pending', 0)} commit(s))"
        )
    if not git.get("base_known", True) and git["commit_count"] > 50:
        issues.append(
            "the branch base is unknown (no reflog entry), so the commit count probably includes other people's work"
        )
    if git["commit_count"] == 0 and git["dirty_count"] == 0:
        facts.append(f"no own commits above {_short_ref(git['base_ref'])} (already merged or empty)")
    if git["dirty_count"] > 0:
        issues.append(f"{git['dirty_count']} uncommitted files in the worktree")
    if git.get("eol_only_count"):
        facts.append(f"{git['eol_only_count']} file(s) differ only in line endings (not counted as work)")
    if merge_outcome == "CONFLICT":
        cpaths = (git.get("merge_vs_default") or {}).get("conflicted_paths") or []
        issues.append(f"CONFLICT with {git['base_ref'] or 'the main branch'} ({len(cpaths)} file(s))")

    if report:
        who = " / ".join(x for x in (report.get("agent"), report.get("model")) if x) or "agent"
        if cross:
            if cross["status"] == "CLAIM_MISMATCH":
                issues.append(
                    f"the report disagrees with Git ({cross['commits_missing']} missing, "
                    f"{cross['commits_off_branch']} off the branch)"
                )
            elif cross["commits_claimed"] > 0:
                facts.append(
                    f"report ({who}): {cross['commits_on_branch']}/{cross['commits_claimed']} "
                    f"commit(s) confirmed on the branch"
                )
            else:
                facts.append(f"a report exists ({who})")
            changed = len(git["files"])
            if cross["commits_off_branch"] == 0 and cross["commits_missing"] == 0:
                if report.get("claimed_files_count", 0) == 0 and changed > 0:
                    issues.append(f"the report names none of the {changed} changed files")
                elif cross["unreported_count"] > 0:
                    issues.append(
                        f"the report does not mention {cross['unreported_count']} of {cross['files_compared']} changed files"
                    )
        if report.get("work_status_required") and report.get("work_status") is None:
            issues.append(
                "the report has no valid work_status (completed/partial/blocked)"
                + (f", it says: {report['work_status_raw']!r}" if report.get("work_status_raw") else "")
            )
    else:
        facts.append("no report in agent_reports/")

    risk = item.get("risk") or {}
    chain = item.get("review_chain") or {}
    if risk.get("level") == "high":
        facts.append("RISKY change: " + "; ".join(risk["reasons"]))
    if chain.get("qualified_reviews"):
        rev_labels = []
        for qr in chain["qualified_reviews"]:
            lbl = qr.get("agent") or qr["path"]
            fd = qr.get("findings")
            if fd and "critical" in fd:
                lbl += f" ({fd['critical']}C/{fd['important']}I/{fd['minor']}M)"
            rev_labels.append(lbl)
        facts.append("reviewed by: " + ", ".join(rev_labels))
    if chain.get("required") and chain.get("missing"):
        issues.append("risky change without a review: " + ", ".join(chain["missing"]))
    stale_names = [
        r.get("agent") or r["path"]
        for r in (item.get("reviews") or [])
        if r.get("qualified", True) and r.get("covers_head") is False
    ]
    if stale_names:
        issues.append("the review does not mention the latest commit of the branch: " + ", ".join(stale_names))
    impl_check = item.get("implementer_check")
    if impl_check:
        facts.append(impl_check["message"].rstrip("."))

    te = item.get("test_evidence") or {}
    te_level = te.get("level", "NONE")
    if te_level in ("FRESH_PASS", "FRESH_FAIL", "STALE") and te.get("sources"):
        top = te["sources"][0]
        count = f"{top['total']} {top['unit']}" if not top["unknown_total"] else "an unknown number of tests"
        cover = (f", covering {top['changed_tests_covered']}/{top['changed_tests_total']} changed test files"
                 if top["changed_tests_total"] else "")
        known_f = te.get("known_failed", top.get("known_failed", 0))
        new_f = te.get("new_failed", top.get("new_failed", top["failed"]))
        fail_txt = (
            f"{known_f} known, {new_f} new failed" if known_f else f"{top['failed']} failed"
        )
        if te_level == "FRESH_PASS":
            facts.append(f"test run recorded after the last change: {count}, {fail_txt}{cover}")
        elif te_level == "FRESH_FAIL":
            issues.append(f"the recorded test run has failures ({fail_txt} of {count}){cover}")
        else:
            issues.append("test results are older than the last code change (tests not re-run since)")
    elif git["commit_count"] > 0 and te_level == "NONE":
        facts.append("no trace of an executed test run")

    df_sum = item.get("diff_findings_summary") or {}
    if df_sum.get("block"):
        issues.append(f"diff rules: {df_sum['block']} block hit(s)")
    elif df_sum.get("warn"):
        facts.append(f"diff rules: {df_sum['warn']} warning(s)")

    cf_sum = item.get("commit_findings_summary") or {}
    if cf_sum.get("block"):
        issues.append(f"commit rules: {cf_sum['block']} block hit(s)")
    elif cf_sum.get("warn"):
        facts.append(f"commit rules: {cf_sum['warn']} warning(s)")

    ok_findings = item.get("owned_key_findings") or []
    ok_blocks = sum(1 for f in ok_findings if f.get("severity") == "block")
    if ok_blocks:
        issues.append(f"owned keys: {ok_blocks} block hit(s)")
    elif ok_findings:
        facts.append(f"owned keys: {len(ok_findings)} warning(s)")

    tc = item.get("test_claim_check") or {}
    if tc.get("verdict") in ("CONTRADICTED", "COUNT_DIFFERS", "STALE_EVIDENCE"):
        issues.append("test claim: " + tc["detail"])
    elif tc.get("verdict") == "UNPROVEN":
        facts.append("the report says tests passed, no trace confirms it")
    elif tc.get("verdict") == "SUPPORTED":
        facts.append("the test claim in the report matches the trace")

    pf = item.get("proof")
    if pf and not git["dirty_count"]:
        c = pf["counts"]
        facts.append(f"proof run at this commit: {c['fixed']} test(s) fixed (failed at base, pass now), "
                     f"{c['new_passing']} new passing")
        if c["broken"]:
            issues.append(f"{c['broken']} test(s) BROKEN by the change (passed at the base, fail now)")
        if pf["head"]["failed"]:
            issues.append(f"{pf['head']['failed']} test(s) still failing at the head")
        if head_outcome(pf) == "unknown":
            issues.append(f"the proof run gave no usable result (exit {pf['head']['exit_code']}, "
                          f"{pf['head']['tests']} tests), so it confirms nothing")
    elif pf:
        issues.append("a proof exists for this commit, but there are uncommitted changes after it")

    vf = verify["freshness"]
    if vf == "FRESH_PASS":
        facts.append("verify PASS (fresh)")
    elif vf == "FRESH_FAIL":
        issues.append("verify FAIL on this state")
    elif vf == "STALE":
        issues.append("the verify stamp is STALE (code changed after the test)")
    else:
        facts.append("no local verify stamp")

    # Determine one clear card state
    if git.get("long_lived"):
        state = "LONG_LIVED"
        return state, (
            f"long-lived local branch: {git['commit_count']} commit(s) above {git['default_ref']}, "
            f"base unknown, {git['dirty_count']} uncommitted files. This is not a single agent's task, "
            "so it is not compared with a report. You can hide it in `.devtruth/ignore`."
        )
    if git.get("merged"):
        state = "MERGED"
        facts.append(f"the branch is already merged into `{git['default_ref']}`")
    elif (item.get("transfer") or {}).get("state") == "transferred":
        tr = item["transfer"]
        n = tr.get("transferred", 0)
        msg = (
            f"{n} of {n} commit(s) already transferred to `{tr.get('integration_ref') or git['base_ref']}` "
            "(patch-id match); conflict and review checks skipped"
        )
        if chain.get("qualified_reviews"):
            rev_labels = []
            for qr in chain["qualified_reviews"]:
                lbl = qr.get("agent") or qr["path"]
                fd = qr.get("findings")
                if fd and "critical" in fd:
                    lbl += f" ({fd['critical']}C/{fd['important']}I/{fd['minor']}M)"
                rev_labels.append(lbl)
            msg += "; reviewed by: " + ", ".join(rev_labels)
        if git["dirty_count"]:
            return "NEEDS_ATTENTION", (
                f"{msg} · ATTENTION: {git['dirty_count']} uncommitted files in the worktree were NOT transferred."
            )
        return "TRANSFERRED", msg + "."
    elif (
        merge_outcome == "CONFLICT"
        or vf == "FRESH_FAIL"
        or te_level == "FRESH_FAIL"
        or df_sum.get("block", 0) > 0
        or cf_sum.get("block", 0) > 0
        or ok_blocks > 0
        or tc.get("verdict") in ("CONTRADICTED", "STALE_EVIDENCE")
        or (cross and cross["status"] == "CLAIM_MISMATCH")
    ):
        state = "NEEDS_ATTENTION"
    elif report and git["dirty_count"] > 0:
        state = "NEEDS_ATTENTION"
    elif report and chain.get("required") and chain.get("missing"):
        state = "NEEDS_ATTENTION"
    elif report:
        state = "READY_FOR_REVIEW"
    elif git["commit_count"] > 0 or git["dirty_count"] > 0:
        state = "IN_PROGRESS"
    else:
        state = "IDLE"

    parts = []
    if facts:
        parts.append("; ".join(facts))
    if issues:
        parts.append("ATTENTION: " + "; ".join(issues))
    return state, " · ".join(parts) + "."


def load_ignore_patterns(repo_path: Path) -> list[str]:
    """Read `.devtruth/ignore` (one fnmatch branch-name pattern per line, `#` starts a comment)."""
    target = repo_path / ".devtruth" / "ignore"
    try:
        lines = target.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    patterns = []
    for line in lines:
        line = line.split("#", 1)[0].strip()
        if line:
            patterns.append(line)
    return patterns


def _merge_with_main_docs(
    scan: Callable[..., list[dict[str, Any]]],
    resolved: Path,
    main_wt: Path | None,
    cfg: ProjectConfig,
) -> list[dict[str, Any]]:
    """Scan `resolved`, falling back to `main_wt` for relative paths the worktree does not have."""
    found = scan(resolved, cfg)
    if main_wt is None:
        return found
    seen = {d["path"] for d in found}
    for d in scan(main_wt, cfg):
        if d["path"] not in seen:
            d["root"] = str(main_wt)  # in place: a copy would lose the deferred claims
            found.append(d)
            seen.add(d["path"])
    return found


def collect_work_items(
    repo_path: Path,
    limit: int | None = 12,
    branches: list[str] | None = None,
    ignore: list[str] | None = None,
    hide_transferred: bool | None = None,
) -> dict[str, Any]:
    """Build the list of unified WorkItem cards for the most recent real work in the repo.

    `branches` restricts to exactly the named branches; `ignore` (default: `.devtruth/ignore`)
    drops branches whose name matches an fnmatch pattern (e.g. long-lived integration branches).
    """
    resolved = repo_path.resolve()
    cfg = load_config(resolved)
    key_re = cfg.key_re
    reviewer_res = [re.compile(pat) for pat in cfg.reviewers]
    default_branch = cfg.default_branch or detect_default_branch(resolved)
    base_branch = cfg.base_branch or default_branch
    patterns = load_ignore_patterns(resolved) if ignore is None else ignore
    fetch_limit = None if branches or limit is None else limit + (10 if patterns else 0)
    only = set(branches) if branches else None
    wt_info = list_worktrees(resolved, base_branch, limit=fetch_limit, only=only)
    br_info = list_local_branches(resolved, base_branch, limit=fetch_limit, only=only)
    main_wt = Path(cfg.inherited_from) if cfg.inherited_from else None
    tasks = _merge_with_main_docs(_scan_task_files, resolved, main_wt, cfg)
    reports = _merge_with_main_docs(_scan_reports, resolved, main_wt, cfg)

    # Index the worktrees by branch
    wt_by_branch: dict[str, dict[str, Any]] = {}
    for wt in wt_info["items"]:
        br = wt["state"].get("branch")
        if br and br not in wt_by_branch:
            wt_by_branch[br] = wt

    # Live agents from Herdr per worktree (only `hc ls`, no screen reading)
    agents_by_branch = assign_to_worktrees(
        live_terminals(), {b: wt["path"] for b, wt in wt_by_branch.items()}
    )

    # Merge the branch candidates (newest branches, without the main one if others are active)
    if branches:
        wanted = set(branches)
        branch_rows = [b for b in br_info["items"] if b["name"] in wanted]
        branches_total = len(branch_rows)
    else:
        all_rows = [
            b
            for b in br_info["items"]
            if not any(fnmatch.fnmatchcase(b["name"], pat) for pat in patterns)
        ]
        branch_rows = [b for b in all_rows if not b["is_default"] and b["name"] != default_branch] or all_rows
        branch_rows = branch_rows[:limit]
        ok_all, all_out, _ = run_git(resolved, ["for-each-ref", "--format=%(refname:short)", "refs/heads"])
        branches_total = max(len(branch_rows), sum(
            1 for name in (all_out.splitlines() if ok_all else [])
            if name not in (default_branch, base_branch) and not any(fnmatch.fnmatchcase(name, pat) for pat in patterns)
        ))

    # Indexing for matching: tasks and reports
    pool_by_branch: dict[str, list[dict[str, Any]]] = {}
    def _branch_docs(wt_path: Path, branch_files: list[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Task files and reports with the branch's own versions first: what it added or changed, from its worktree."""
        own = {_RENAME_BRACES_RE.sub(r"\1", f).replace("//", "/").rsplit(" => ", 1)[-1] for f in branch_files}
        if wt_path == resolved or not own:
            return tasks, reports
        merged_docs = []
        for scan, shared in ((_scan_task_files, tasks), (_scan_reports, reports)):
            found = scan(wt_path, cfg, only=own)
            for d in found:
                d["root"] = str(wt_path)  # in place: a copy would lose the deferred claims
            paths = {d["path"] for d in found}
            merged_docs.append(found + [d for d in shared if d["path"] not in paths])
        return merged_docs[0], merged_docs[1]

    def _find_task(branch_name: str, tasks: list[dict[str, Any]]) -> dict[str, Any] | None:
        slug = _slug(branch_name)
        key_in_branch = key_re.search(branch_name)
        branch_task_key = key_in_branch.group(1).upper() if key_in_branch else None
        # 1) Exact branch_hint in the task file
        for t in tasks:
            if t["branch_hint"] and t["branch_hint"].lower() == branch_name.lower():
                return t
        # 2) Task key in the branch name (e.g. fix-t439 -> T-439); only when the key is unambiguous
        if branch_task_key:
            same = [t for t in tasks if t["task_key"] == branch_task_key]
            if len(same) == 1:
                return same[0]
        # 3) Branch slug in the task file name
        if len(slug) >= 4:
            for t in tasks:
                if slug in t["name"]:
                    return t
        return None

    def _find_reports(
        branch_name: str,
        task_key: str | None,
        own_shas: set[str] | None = None,
        equiv_shas: set[str] | None = None,
        *,
        reports: list[dict[str, Any]],
    ) -> tuple[dict[str, Any] | None, str | None, list[dict[str, Any]]]:
        slug = _slug(branch_name)
        impl_report: dict[str, Any] | None = None
        pr_draft_path: str | None = None
        review_reports: list[dict[str, Any]] = []
        commit_pool = (own_shas or set()) | (equiv_shas or set())
        for r in reports:
            matched = False
            if r["branch_hint"] and r["branch_hint"].lower() == branch_name.lower():
                matched = True
            elif task_key and task_key in r["task_keys"]:
                matched = True
            elif len(slug) >= 4 and slug in r["name"]:
                matched = True
            elif r["is_review"] and commit_pool and r["claimed_commits"]:
                matched = any(
                    cand.startswith(c) or c.startswith(cand)
                    for c in r["claimed_commits"]
                    for cand in commit_pool
                )
            if not matched:
                continue
            if r["is_pr_draft"]:
                if pr_draft_path is None:
                    pr_draft_path = r["path"]
            elif r["is_review"]:
                review_reports.append(r)
            else:
                if impl_report is None:
                    impl_report = r
        return impl_report, pr_draft_path, review_reports

    def _build_one(br: dict[str, Any]) -> dict[str, Any]:
        branch_name = br["name"]
        wt = wt_by_branch.get(branch_name)
        wt_path = Path(wt["path"]) if wt else resolved
        dirty_files = (
            (wt["state"]["changed_files"] + wt["state"]["untracked_files"]) if wt else []
        )

        diff_info = _branch_diff_summary(resolved, branch_name, base_branch)
        branch_tasks, branch_reports = _branch_docs(wt_path, [*diff_info["files"], *dirty_files])
        task = _find_task(branch_name, branch_tasks)
        task_key = task["task_key"] if task else None
        if not task_key:
            m = key_re.search(branch_name)
            task_key = m.group(1).upper() if m else None

        pool_by_branch[branch_name] = branch_reports
        # Long-lived local branch (unknown base, hundreds of commits): comparing it with one task makes no sense.
        long_lived = (not diff_info["base_known"]) and diff_info["commit_count"] > 300
        if long_lived:
            impl_report, pr_draft_path, review_reports = None, None, []
        else:
            impl_report, pr_draft_path, review_reports = _find_reports(branch_name, task_key, reports=branch_reports)
        if not task_key and impl_report and impl_report["task_keys"]:
            task_key = impl_report["task_keys"][0]
        merged = False
        if not dirty_files:
            targets = []
            for t in (base_branch, f"origin/{base_branch}" if base_branch else None, default_branch, f"origin/{default_branch}" if default_branch else None):
                if t and t != branch_name and t not in targets:
                    targets.append(t)
            for target in targets:
                ok_m, _, _ = run_git(resolved, ["merge-base", "--is-ancestor", branch_name, target])
                if ok_m:
                    merged = True
                    break
        cross = (
            _cross_check_report_on_branch(
                resolved,
                branch_name,
                impl_report,
                diff_info["files"],
                dirty_files,
                task_file=task["path"] if task else None,
                ignore_globs=cfg.report_ignore_globs,
                is_review=lambda p: is_review_report(resolved, cfg, branch_name, wt_path if wt else None, p),
            )
            if impl_report
            else None
        )
        verify = (
            read_verify_stamp(wt_path)
            if wt
            else {"freshness": "UNVERIFIED", "reason": "The branch has no active worktree.", "stamp": None}
        )

        title = (
            (task["title"] if task else None)
            or (impl_report["title"] if impl_report else None)
            or br["subject"]
            or branch_name
        )

        impl_check = None
        if task and task.get("implementer") and impl_report and impl_report.get("agents"):
            task_impl = task["implementer"]
            rep_agents = impl_report["agents"]
            if not any(a.lower() == task_impl.lower() for a in rep_agents):
                impl_check = {
                    "code": "IMPLEMENTER_MISMATCH",
                    "severity": "warning",
                    "task_implementer": task_impl,
                    "report_agents": rep_agents,
                    "message": (
                        f"IMPLEMENTER_MISMATCH: task names `{task_impl}`, "
                        f"report header names `{', '.join(rep_agents)}`."
                    ),
                }

        item: dict[str, Any] = {
            "task_key": task_key,
            "title": title,
            "branch": branch_name,
            "head_sha": br["short_sha"],
            "age_seconds": br["age_seconds"],
            "worktree_path": wt["path"] if wt else None,
            "task_file": task["path"] if task else None,
            "task_root": task.get("root") if task else None,  # worktree it was read from; None = main folder
            "task_implementer": task.get("implementer") if task else None,
            "implementer_check": impl_check,
            "pr_draft": pr_draft_path,
            "git": {
                "base_ref": diff_info["base_ref"],
                "default_ref": diff_info["default_ref"],
                "base_is_default": diff_info["base_is_default"],
                "base_is_branch": diff_info["base_is_branch"],
                "ahead_of_default": diff_info["ahead_of_default"],
                "base_known": diff_info["base_known"],
                "commit_count": diff_info["commit_count"],
                "insertions": diff_info["insertions"],
                "deletions": diff_info["deletions"],
                "files": diff_info["files"],
                "files_count": len(diff_info["files"]),
                "dirty_count": len(dirty_files),
                "dirty_sample": dirty_files[:10],
                "eol_only_count": len(wt["state"]["eol_only_files"]) if wt else 0,
                "last_commit_subject": br["subject"],
                "merge_vs_default": br.get("merge_vs_default"),
                "merged": merged,
                "long_lived": long_lived,
            },
            "transfer": {
                "state": "none",
                "transferred": 0,
                "likely": 0,
                "pending": 0,
                "integration_ref": None,
                "matched": [],
            },
            "report": (
                {
                    "path": impl_report["path"],
                    "root": impl_report.get("root"),
                    "agent": impl_report["agent"],
                    "agents": impl_report["agents"],
                    "model": impl_report["model"],
                    "work_status": impl_report["work_status"],
                    "work_status_raw": impl_report["work_status_raw"],
                    "work_status_required": cfg.require_work_status,
                    "claimed_files_count": len(impl_report["claimed_paths"]),
                    "test_claims": impl_report["test_claims"],
                }
                if impl_report
                else None
            ),
            "cross_check": cross,
            "verify": verify,
            "live_agents": agents_by_branch.get(branch_name, []),
            "reviews": [],
            "_raw_reviews": review_reports,
        }
        return item

    with ThreadPoolExecutor(max_workers=8) as pool:
        items = list(pool.map(_build_one, branch_rows))

    # Expensive transfer & review matching runs ONLY for branches that have a task or report,
    # sharing one TransferCache across the whole run.
    tcache = TransferCache()
    for item in items:
        git = item["git"]
        raw_reviews = item.pop("_raw_reviews", [])
        if git.get("long_lived") or not (item["task_file"] or item["report"] or raw_reviews):
            continue

        branch_name = item["branch"]
        if cfg.base_branch:
            integration_ref = cfg.base_branch
        elif git.get("base_known") and git.get("base_is_branch"):
            integration_ref = git["base_ref"]
        else:
            integration_ref = default_branch

        transfer = branch_transfer_status(resolved, integration_ref, branch_name, cache=tcache)
        item["transfer"] = transfer

        # Collect branch-own commits + cherry-pick equivalents so reviews citing either match cleanly.
        own_shas: set[str] = set()
        if git.get("base_ref") and git["base_ref"] != branch_name and git["commit_count"] > 0:
            ok_rl, rl_out, _ = run_git(
                resolved, ["rev-list", f"-n100", f"{git['base_ref']}..{branch_name}"]
            )
            if ok_rl and rl_out:
                own_shas = {line.strip() for line in rl_out.splitlines() if line.strip()}
        equiv_shas = {m["as"] for m in transfer.get("matched") or [] if m.get("as")}
        if own_shas or equiv_shas:
            _, _, expanded_reviews = _find_reports(
                branch_name, item["task_key"], own_shas=own_shas, equiv_shas=equiv_shas, reports=pool_by_branch[branch_name]
            )
            seen_paths = {r["path"] for r in raw_reviews}
            for er in expanded_reviews:
                if er["path"] not in seen_paths:
                    raw_reviews.append(er)
                    seen_paths.add(er["path"])

        head_equiv: str | None = None
        ok_hd, hd_out, _ = run_git(resolved, ["rev-parse", branch_name])
        full_head = hd_out.strip() if ok_hd else ""
        if full_head:
            for m in transfer.get("matched") or []:
                if m.get("match") == "patch" and m.get("sha") and full_head.startswith(m["sha"]):
                    head_equiv = m.get("as")
                    break

        impl_agents_lower = {
            a.lower() for a in ((item.get("report") or {}).get("agents") or [])
        }
        enriched_reviews: list[dict[str, Any]] = []
        for r in raw_reviews:
            rev_agents = r.get("agents") or []
            rev_agent_str = (r.get("agent") or "").strip()
            independent: bool | None = True
            if not rev_agents or not impl_agents_lower:
                independent = None  # one of the two is not named, so this may be a self-review
            else:
                if any(a.lower() in impl_agents_lower for a in rev_agents):
                    independent = False
            matches_pattern = (
                True
                if not reviewer_res
                else bool(rev_agent_str and any(pat.search(rev_agent_str) for pat in reviewer_res))
            )
            qualified = (not cfg.review_independent or independent) and matches_pattern
            enriched_reviews.append(
                {
                    "path": r["path"],
                    "agent": r["agent"],
                    "model": r["model"],
                    "work_status": r["work_status"],
                    "covers_head": _review_covers_head(
                        resolved, branch_name, r["claimed_commits"], head_equiv=head_equiv
                    ),
                    "independent": independent,
                    "matches_reviewer_pattern": matches_pattern,
                    "qualified": qualified,
                    "findings": r.get("findings"),
                }
            )
        item["reviews"] = enriched_reviews

    # Risk from Git (size of change) and the review chain; relative size is computed among all tasks in the overview.
    peers = [
        i["git"]["files_count"]
        for i in items
        if not i["git"].get("long_lived") and not i["git"].get("merged") and i["git"]["commit_count"] > 0
    ]
    for item in items:
        wt = item.get("worktree_path")
        item["test_evidence"] = (
            {"level": "NONE", "sources": [], "reason": "Not applicable.",
             "known_failed": 0, "new_failed": 0, "known_failures": [], "new_failures": []}
            if item["git"].get("long_lived") or item["git"].get("merged")
            else collect_test_evidence(
                Path(wt) if wt else None, item["branch"], item["git"]["files"],
                cfg.test_markers, cfg.test_result_globs,
                known_failures=cfg.known_failures,
            )
        )
        has_work_docs = bool(item.get("task_file") or item.get("report") or item.get("reviews"))
        is_transferred = (item.get("transfer") or {}).get("state") == "transferred"
        active_with_docs = (
            has_work_docs
            and not is_transferred
            and not item["git"].get("long_lived")
            and not item["git"].get("merged")
            and item["git"].get("commit_count", 0) > 0
        )
        diff_findings = (
            scan_diff_rules(resolved, item["git"].get("base_ref"), item["branch"], cfg.diff_rules)
            if active_with_docs
            else []
        )
        item["diff_findings"] = diff_findings
        item["diff_findings_summary"] = summarize_diff_findings(diff_findings)
        commit_findings = (
            scan_branch_commit_rules(resolved, item["git"].get("base_ref"), item["branch"], cfg.commit_rules)
            if active_with_docs and cfg.commit_rules
            else []
        )
        item["commit_findings"] = commit_findings
        item["commit_findings_summary"] = summarize_commit_findings(commit_findings)
        owned_key_findings = (
            scan_owned_key_files(
                resolved,
                item["git"].get("base_ref"),
                item["branch"],
                cfg.owned_key_files,
                severity=cfg.owned_key_severity,
            )
            if active_with_docs and cfg.owned_key_files
            else []
        )
        item["owned_key_findings"] = owned_key_findings
        proof = None if item["git"].get("long_lived") or item["git"].get("merged") else read_proof(resolved, item["branch"])
        item["proof"] = proof
        outcome = head_outcome(proof) if proof else "unknown"
        if proof and outcome != "unknown" and not item["git"]["dirty_count"]:
            hd = proof["head"]
            changed_tests = [t for t in changed_test_files(item["git"]["files"], cfg.test_markers)
                             if run_git(resolved, ["cat-file", "-e", f"{item['branch']}:{t}"])[0]]
            covered_tests = hd.get("changed_tests_covered") or []
            src = {
                "kind": "proof", "path": f"devtruth prove @ {proof['head_sha'][:8]}", "age_seconds": 0,
                "after_last_change": True, "total": hd["tests"], "failed": hd["failed"],
                "skipped": hd.get("skipped", 0), "unit": "tests", "unknown_total": hd["tests"] == 0,
                "changed_tests_covered": sum(t in covered_tests for t in changed_tests),
                "changed_tests_total": len(changed_tests),
            }
            ev = item["test_evidence"]
            ev["sources"] = [src] + ev.get("sources", [])
            ev["level"] = "FRESH_FAIL" if outcome == "fail" else "FRESH_PASS"
            ev["changed_tests_missing"] = [t for t in changed_tests if t not in covered_tests]
            ev["reason"] = "devtruth prove ran the tests at the base and at this exact commit."
        item["test_claim_check"] = judge_test_claims(
            (item.get("report") or {}).get("test_claims"), item["test_evidence"]
        )
        item["risk"] = _assess_risk(item, peers, cfg)
        item["review_chain"] = _assess_review_chain(item, cfg)
        state, summary_text = _build_developer_summary(item)
        item["state"] = state
        item["developer_summary"] = summary_text

    # Sort: NEEDS_ATTENTION first, then READY_FOR_REVIEW, IN_PROGRESS, IDLE, TRANSFERRED, MERGED, LONG_LIVED
    rank = {
        "NEEDS_ATTENTION": 0,
        "READY_FOR_REVIEW": 1,
        "IN_PROGRESS": 2,
        "IDLE": 3,
        "TRANSFERRED": 4,
        "MERGED": 5,
        "LONG_LIVED": 6,
    }
    items.sort(key=lambda it: (rank.get(it["state"], 9), it["age_seconds"] or 10**9))

    transferred_count = sum(1 for i in items if i["state"] == "TRANSFERRED")
    summary = {
        "transferred": transferred_count,
        "ready": sum(1 for i in items if i["state"] == "READY_FOR_REVIEW"),
        "not_ready": sum(1 for i in items if i["state"] == "NEEDS_ATTENTION"),
        "risky_without_review": sum(
            1
            for i in items
            if i["state"] not in ("TRANSFERRED", "MERGED", "LONG_LIVED")
            and (i.get("risk") or {}).get("level") == "high"
            and not any(
                r.get("qualified", True)
                for r in (i.get("reviews") or [])
            )
        ),
        "stale_tests": sum(
            1
            for i in items
            if i["state"] not in ("TRANSFERRED", "MERGED", "LONG_LIVED")
            and (i.get("test_evidence") or {}).get("level") == "STALE"
        ),
    }

    do_hide = cfg.hide_transferred if hide_transferred is None else hide_transferred
    shown_items = [i for i in items if i["state"] != "TRANSFERRED"] if do_hide else items
    transferred_hidden = transferred_count if do_hide else 0

    return {
        "repo_path": str(resolved),
        "config_source": cfg.source,
        "default_branch": default_branch,
        "base_branch": base_branch,
        "branches_checked": len(items),
        "branches_total": branches_total,
        "items": shown_items,
        "summary": summary,
        "counts": {
            "total": len(shown_items),
            "needs_attention": sum(1 for i in shown_items if i["state"] == "NEEDS_ATTENTION"),
            "ready_for_review": sum(1 for i in shown_items if i["state"] == "READY_FOR_REVIEW"),
            "in_progress": sum(1 for i in shown_items if i["state"] == "IN_PROGRESS"),
            "transferred": transferred_count,
            "transferred_hidden": transferred_hidden,
            "merged": sum(1 for i in shown_items if i["state"] == "MERGED"),
            "long_lived": sum(1 for i in shown_items if i["state"] == "LONG_LIVED"),
        },
    }


def resolve_branch_target(repo_path: Path, target: str) -> str:
    """Resolve either an exact branch name or a task key (e.g. `T-547`) to a local branch name."""
    resolved = repo_path.resolve()
    name = target.strip()
    if not name:
        raise ValueError("Empty branch or task key.")
    ok, _, _ = run_git(resolved, ["rev-parse", "--verify", "--quiet", f"refs/heads/{name}"])
    if ok:
        return name

    cfg = load_config(resolved)
    want_key = name.upper()
    main_wt = Path(cfg.inherited_from) if cfg.inherited_from else None
    tasks = _merge_with_main_docs(_scan_task_files, resolved, main_wt, cfg)
    for t in tasks:
        if (t.get("task_key") or "").upper() == want_key and t.get("branch_hint"):
            bh = t["branch_hint"]
            ok_b, _, _ = run_git(resolved, ["rev-parse", "--verify", "--quiet", f"refs/heads/{bh}"])
            if ok_b:
                return bh

    ok_br, out_br, _ = run_git(resolved, ["for-each-ref", "--format=%(refname:short)", "refs/heads"])
    local_branches = [br.strip() for br in out_br.splitlines() if br.strip()] if ok_br and out_br else []
    if local_branches:
        key_re = cfg.key_re
        for b in local_branches:
            m = key_re.search(b)
            if m and m.group(1).upper() == want_key:
                return b
        # Fallback: match branch slug against task file name (e.g. T-550-biblioteka-popravke-otprema -> radovan/biblioteka-popravke-otprema)
        for t in tasks:
            if (t.get("task_key") or "").upper() == want_key:
                for b in local_branches:
                    slug = _slug(b)
                    if len(slug) >= 4 and slug in t["name"]:
                        return b

    reports = _merge_with_main_docs(_scan_reports, resolved, main_wt, cfg)
    for r in reports:
        if want_key in (r.get("task_keys") or []) and r.get("branch_hint"):
            bh = r["branch_hint"]
            ok_b, _, _ = run_git(resolved, ["rev-parse", "--verify", "--quiet", f"refs/heads/{bh}"])
            if ok_b:
                return bh
    for r in reports:
        if want_key in (r.get("task_keys") or []):
            for b in local_branches:
                slug = _slug(b)
                if len(slug) >= 4 and slug in r["name"]:
                    return b

    raise ValueError(f"Could not resolve branch or task `{target}` in {resolved}.")
