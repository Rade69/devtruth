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

from devtruth.config import ProjectConfig, branch_hint_re, load_config, matches_any_glob
from devtruth.git_truth import (
    TransferCache,
    check_commit_transfer,
    detect_default_branch,
    find_worktree_for_branch,
    read_git_state,
    run_git,
)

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


_FOLDER_TOKEN_RE = re.compile(
    r"(?:"
    r"`((?:\./)?[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*/?)`"
    r"|(?<![A-Za-z0-9_./-])((?:\./)?[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*/)"
    r")"
)


def extract_claimed_folders(text: str) -> list[str]:
    """Extract folder paths mentioned in a report (e.g. `app/Agent/Library/` or `tests/Unit/Agent/Library`)."""
    cleaned = _URL_RE.sub(" ", text)
    found: list[str] = []
    seen: set[str] = set()
    for match in _FOLDER_TOKEN_RE.finditer(cleaned):
        raw = (match.group(1) or match.group(2) or "").removeprefix("./").rstrip("/")
        if not raw or raw in (".", ".."):
            continue
        if "/" not in raw and not (match.group(2) or match.group(1) or "").endswith("/"):
            continue
        if raw.split("/", 1)[0] in ("tmp", "home", "usr", "etc", "var"):
            continue
        if Path(raw).suffix.lower() in _KNOWN_EXTENSIONS:
            continue
        if raw not in seen:
            seen.add(raw)
            found.append(raw)
    return found


_COMMAND_SECTION_RE = re.compile(
    r"\b(?:provjer\w*|komand\w*|testov\w*|izvrš\w*|verifikac\w*|commands?|tests?|verification|checks?|evidence|read[- ]?only|impact)\b",
    re.IGNORECASE,
)


def _is_read_only_mention(text: str, path_str: str, read_only_words: list[str]) -> bool:
    """True if every mention of `path_str` is in a test/command section or next to a `read_only_words` token."""
    words_alt = "|".join(re.escape(w) for w in read_only_words if w.strip())
    ro_re = re.compile(rf"(?<!\w)(?:{words_alt})(?!\w)", re.IGNORECASE) if words_alt else None
    in_cmd_section = False
    section_level = 0
    saw_mention = False
    for line in text.splitlines():
        hm = re.match(r"^(#+)\s+(.*)", line)
        if hm:
            lvl = len(hm.group(1))
            if _COMMAND_SECTION_RE.search(hm.group(2)):
                in_cmd_section = True
                section_level = lvl
            elif in_cmd_section and lvl <= section_level:
                in_cmd_section = False
                section_level = 0
        if path_str in line:
            saw_mention = True
            if in_cmd_section:
                continue
            if ro_re and ro_re.search(line):
                continue
            return False
    return saw_mention


def path_covered_by_folders(path: str, folders: list[str]) -> bool:
    """True if `path` lies underneath any mentioned folder (exact prefix match on `/` boundary)."""
    norm = path.replace("\\", "/").lstrip("./")
    for folder in folders:
        f = folder.replace("\\", "/").strip("./").rstrip("/")
        if f and norm.startswith(f + "/"):
            return True
    return False


def _verify_commit(
    repo_path: Path,
    sha: str,
    target_ref: str = "HEAD",
    cache: TransferCache | None = None,
) -> dict[str, Any]:
    """Check one commit SHA against Git: exists, on `target_ref`, transferred, and touched files."""
    ok_type, type_out, _ = run_git(repo_path, ["cat-file", "-t", sha])
    if not ok_type or type_out.strip() != "commit":
        return {
            "claimed": sha,
            "exists": False,
            "on_head": False,
            "on_branch": False,
            "transferred_as": None,
            "transfer_match": None,
            "full_sha": None,
            "subject": None,
            "files": [],
        }

    ok_full, full_out, _ = run_git(repo_path, ["rev-parse", sha])
    full_sha = full_out.strip() if ok_full else sha

    ok_anc, _, _ = run_git(repo_path, ["merge-base", "--is-ancestor", full_sha, target_ref])
    ok_subj, subj_out, _ = run_git(repo_path, ["show", "-s", "--format=%s", full_sha])
    subject = subj_out.strip() if ok_subj else None
    ok_files, files_out, _ = run_git(
        repo_path, ["diff-tree", "--no-commit-id", "--name-only", "-r", "--root", full_sha]
    )
    files = [line.strip() for line in files_out.splitlines() if line.strip()] if ok_files else []

    transferred_as: str | None = None
    transfer_match: str | None = None
    if not ok_anc:
        tr = check_commit_transfer(repo_path, target_ref, full_sha, subject=subject, cache=cache)
        if tr:
            transferred_as = tr["as"]
            transfer_match = tr["match"]

    return {
        "claimed": sha,
        "exists": True,
        "on_head": ok_anc,
        "on_branch": ok_anc,
        "transferred_as": transferred_as,
        "transfer_match": transfer_match,
        "full_sha": full_sha,
        "subject": subject,
        "files": files,
    }


def _branch_exists(repo_path: Path, name: str) -> bool:
    if not name:
        return False
    ok, _, _ = run_git(repo_path, ["rev-parse", "--verify", "--quiet", f"refs/heads/{name}"])
    return ok


def _extract_branch_hint(text: str, cfg: ProjectConfig) -> str | None:
    """Extract a hinted branch name from front matter (`branch:`) or body (`branch_hint_words`)."""
    if text.startswith("---"):
        for line in text.splitlines()[1:40]:
            if line.strip() == "---":
                break
            m = re.match(r"^branch:\s*(.+)$", line.strip(), re.IGNORECASE)
            if m:
                val = m.group(1).strip().strip("'\"")
                if val:
                    return val
    m = branch_hint_re(cfg.branch_hint_words).search(text[:4000])
    return m.group(1) if m else None


def _pick_preferred_branch(candidates: list[str], exclude: set[str]) -> str | None:
    if not candidates:
        return None
    preferred = [b for b in candidates if b not in exclude]
    pool = preferred or candidates
    return sorted(pool)[0]


def _resolve_report_branch(
    repo_path: Path,
    text: str,
    claimed_commits: list[str],
    cfg: ProjectConfig,
    explicit_branch: str | None,
    base_candidates: set[str],
) -> tuple[str | None, str]:
    """Determine the report's branch: --branch -> report text hint -> first valid commit."""
    if explicit_branch:
        if _branch_exists(repo_path, explicit_branch):
            return explicit_branch, "arg"
        ok, _, _ = run_git(repo_path, ["rev-parse", "--verify", "--quiet", f"{explicit_branch}^{{commit}}"])
        if ok:
            return explicit_branch, "arg"

    hint = _extract_branch_hint(text, cfg)
    if hint and _branch_exists(repo_path, hint):
        return hint, "hint"

    # Prefer a local branch whose tip matches the first valid claimed commit, then any containing it.
    first_valid: str | None = None
    for sha in claimed_commits:
        ok_t, t_out, _ = run_git(repo_path, ["cat-file", "-t", sha])
        if ok_t and t_out.strip() == "commit":
            ok_f, f_out, _ = run_git(repo_path, ["rev-parse", sha])
            first_valid = f_out.strip() if ok_f else sha
            break

    if first_valid:
        ok_pt, pt_out, _ = run_git(
            repo_path, ["for-each-ref", f"--points-at={first_valid}", "--format=%(refname:short)", "refs/heads"]
        )
        tips = [line.strip() for line in pt_out.splitlines() if line.strip()] if ok_pt else []
        picked = _pick_preferred_branch(tips, base_candidates)
        if picked:
            return picked, "commit"

        ok_ct, ct_out, _ = run_git(
            repo_path, ["branch", "--contains", first_valid, "--format=%(refname:short)"]
        )
        containing = [line.strip() for line in ct_out.splitlines() if line.strip()] if ok_ct else []
        picked = _pick_preferred_branch(containing, base_candidates)
        if picked:
            return picked, "commit"

    return None, "unknown"


def _resolve_repo_relative(repo_path: Path, path_str: str) -> str | None:
    """Try to match a shortened path (e.g. `tasks/task_files.py`) with a real path in the repo."""
    if (repo_path / path_str).exists():
        return path_str
    return None


def review_name_re(cfg: ProjectConfig) -> re.Pattern[str]:
    words = "|".join(re.escape(w) for w in cfg.review_words) or "review"
    return re.compile(rf"(?:^|[-_ ])(?:{words})(?:[-_ .]|$)", re.IGNORECASE)


def is_review_report(repo_path: Path, cfg: ProjectConfig, branch: str | None, wt_path: Path | None, rel: str) -> bool:
    """A reviewer's report among the agent reports: it is not a change the implementer has to mention."""
    globs = [g for pat in cfg.report_globs for g in (pat, pat.replace("**/", ""))]
    if not matches_any_glob(rel, globs):
        return False
    if review_name_re(cfg).search(Path(rel).stem):
        return True
    try:
        text = ((wt_path or repo_path) / rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        ok, text, _ = run_git(repo_path, ["show", f"{branch}:{rel}"]) if branch else (False, "", "")
        if not ok:
            return False
    head = text[:800]
    return bool(head.startswith("---") and re.search(r"^report_type:\s*[\"']?review\b", head, re.MULTILINE))


def _file_exists_for_branch(repo_path: Path, target_branch: str | None, wt_path: Path | None, path_str: str) -> bool:
    if wt_path is not None and (wt_path / path_str).exists():
        return True
    if target_branch:
        ok, _, _ = run_git(repo_path, ["cat-file", "-e", f"{target_branch}:{path_str}"])
        if ok:
            return True
    return _resolve_repo_relative(repo_path, path_str) is not None


def audit_report(
    repo_path: Path,
    report_path: Path,
    base_ref: str | None = None,
    branch: str | None = None,
    root: str | None = None,
) -> dict[str, Any]:
    """Deterministically compare the claims of a Markdown report with the real Git state."""
    repo = repo_path.resolve()
    home = Path(root).resolve() if root else repo  # the folder the report lives in (a worktree or `repo`)
    report = report_path if report_path.is_absolute() else (home / report_path)
    report = report.resolve()

    if not report.is_file():
        return {
            "ok": False,
            "error": f"Report does not exist: {report}",
            "verdict": "ERROR",
        }

    try:
        self_rel = report.relative_to(home).as_posix()
    except ValueError:
        self_rel = None

    cfg = load_config(repo)
    default_branch = cfg.default_branch or detect_default_branch(repo)
    project_base = cfg.base_branch or default_branch
    base_candidates = {b for b in (default_branch, project_base) if b}

    text = report.read_text(encoding="utf-8", errors="replace")
    claimed_commits = extract_claimed_commits(text, repo)
    claimed_paths = extract_claimed_paths(text, self_rel_path=self_rel)

    target_branch, branch_source = _resolve_report_branch(
        repo, text, claimed_commits, cfg, branch, base_candidates
    )
    target_ref = target_branch or "HEAD"
    tcache = TransferCache()

    commit_results = [_verify_commit(repo, sha, target_ref=target_ref, cache=tcache) for sha in claimed_commits]
    valid_commits = [c for c in commit_results if c["exists"]]
    missing_commits = [c for c in commit_results if not c["exists"]]
    transferred_commits = [c for c in valid_commits if not c["on_head"] and c["transfer_match"] == "patch"]
    likely_transferred_commits = [
        c for c in valid_commits if not c["on_head"] and c["transfer_match"] == "subject"
    ]
    off_head_commits = [
        c for c in valid_commits if not c["on_head"] and c["transfer_match"] not in ("patch", "subject")
    ]

    warnings: list[str] = []
    scope_reliable = target_branch is not None
    branch_base: str | None = base_ref
    wt_path: Path | None = None
    dirty_set: set[str] = set()
    actual_touched: set[str] = set()
    comparison_scope: str

    if target_branch is not None:
        wt_path = find_worktree_for_branch(repo, target_branch)
        if wt_path is not None:
            wt_state = read_git_state(wt_path)
            if wt_state.observation_ok:
                dirty_set = set(wt_state.changed_files) | set(wt_state.untracked_files)

        if branch_base is None and project_base and target_branch != project_base:
            from devtruth.work_items import _detect_base

            detected_base, _, _, _ = _detect_base(repo, target_branch, project_base)
            branch_base = detected_base

        if branch_base and branch_base != target_branch:
            ok_diff, diff_out, _ = run_git(repo, ["diff", "--name-only", f"{branch_base}...{target_branch}"])
            if ok_diff:
                actual_touched.update(line.strip() for line in diff_out.splitlines() if line.strip())
            actual_touched.update(dirty_set)
            wt_note = " + branch worktree dirty files" if dirty_set else ""
            comparison_scope = f"branch `{target_branch}` ({branch_base}...{target_branch}){wt_note}"
        elif valid_commits:
            for commit in valid_commits:
                actual_touched.update(commit["files"])
            actual_touched.update(dirty_set)
            wt_note = " + branch worktree dirty files" if dirty_set else ""
            comparison_scope = f"branch `{target_branch}`: {len(valid_commits)} mentioned commit(s){wt_note}"
        else:
            ok_head, head_out, _ = run_git(
                repo, ["diff-tree", "--no-commit-id", "--name-only", "-r", "--root", target_branch]
            )
            if ok_head:
                actual_touched.update(line.strip() for line in head_out.splitlines() if line.strip())
            actual_touched.update(dirty_set)
            comparison_scope = f"branch `{target_branch}` tip commit (the report named no valid commit)"
    else:
        warnings.append(
            "BRANCH_UNKNOWN: could not determine the report's branch; compared against HEAD + working tree (unreliable scope)."
        )
        git_state = read_git_state(repo)
        dirty_set = set(git_state.changed_files) | set(git_state.untracked_files)
        if base_ref:
            ok_diff, diff_out, _ = run_git(repo, ["diff", "--name-only", f"{base_ref}...HEAD"])
            if ok_diff:
                actual_touched.update(line.strip() for line in diff_out.splitlines() if line.strip())
            actual_touched.update(dirty_set)
            comparison_scope = f"BRANCH_UNKNOWN (unreliable): diff {base_ref}...HEAD + dirty working tree"
        elif valid_commits:
            for commit in valid_commits:
                actual_touched.update(commit["files"])
            actual_touched.update(dirty_set)
            comparison_scope = (
                f"BRANCH_UNKNOWN (unreliable): {len(valid_commits)} mentioned commit(s) + dirty working tree"
            )
        else:
            ok_head, head_out, _ = run_git(
                repo, ["diff-tree", "--no-commit-id", "--name-only", "-r", "--root", "HEAD"]
            )
            if ok_head:
                actual_touched.update(line.strip() for line in head_out.splitlines() if line.strip())
            actual_touched.update(dirty_set)
            comparison_scope = "BRANCH_UNKNOWN (unreliable): HEAD commit + dirty working tree"

    # Do not report the report itself as an "unreported change"
    if self_rel:
        actual_touched.discard(self_rel)

    files_verified: list[dict[str, Any]] = []
    files_not_touched: list[dict[str, Any]] = []
    files_read_only_skipped = 0
    matched_actual: set[str] = set()

    for claimed in claimed_paths:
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
            exists_in_repo = _file_exists_for_branch(repo, target_branch, wt_path, claimed)
            if exists_in_repo and (
                matches_any_glob(claimed, cfg.report_ignore_globs)
                or _is_read_only_mention(text, claimed, cfg.read_only_words)
            ):
                files_read_only_skipped += 1
                continue
            files_not_touched.append(
                {
                    "claimed": claimed,
                    "exists_in_repo": exists_in_repo,
                }
            )

    claimed_folders = extract_claimed_folders(text)
    for p in list(actual_touched):
        if p not in matched_actual and path_covered_by_folders(p, claimed_folders):
            matched_actual.add(p)

    raw_unreported = sorted(actual_touched - matched_actual)
    unreported_ignored = [
        p for p in raw_unreported
        if matches_any_glob(p, cfg.report_ignore_globs) or is_review_report(repo, cfg, target_branch, wt_path, p)
    ]
    unreported_changes = [p for p in raw_unreported if p not in unreported_ignored]

    # Deterministic verdict
    if not claimed_commits and not claimed_paths:
        verdict = "NO_CLAIMS_FOUND"
    elif missing_commits or off_head_commits:
        verdict = "CLAIM_MISMATCH"
    elif any(not item["exists_in_repo"] for item in files_not_touched):
        verdict = "CLAIM_MISMATCH"
    elif unreported_changes or files_not_touched or likely_transferred_commits:
        verdict = "VERIFIED_WITH_WARNINGS"
    else:
        verdict = "VERIFIED"

    action_items: list[str] = []
    if target_branch is None:
        action_items.append(
            "BRANCH_UNKNOWN: add `- Branch: \\`<branch>\\`` to the report or pass `--branch <branch>`."
        )
    if missing_commits:
        shas = ", ".join(c["claimed"] for c in missing_commits[:5])
        action_items.append(
            f"Missing commit(s) ({shas}): replace with real SHAs from `git log --oneline` or remove typos."
        )
    if off_head_commits:
        shas = ", ".join(c["claimed"] for c in off_head_commits[:5])
        action_items.append(
            f"Commit(s) not on `{target_ref}` ({shas}): verify the branch name or note if they were rewritten/rebased."
        )
    missing_files = [f["claimed"] for f in files_not_touched if not f["exists_in_repo"]]
    if missing_files:
        action_items.append(
            f"Nonexistent file(s) ({', '.join(missing_files[:5])}): fix typo or remove paths that do not exist."
        )
    untouched_files = [f["claimed"] for f in files_not_touched if f["exists_in_repo"]]
    if untouched_files:
        action_items.append(
            f"Mentioned but untouched in scope ({', '.join(untouched_files[:5])}): clarify they were only read/referenced, not changed."
        )
    if unreported_changes:
        action_items.append(
            f"Unreported change(s) ({len(unreported_changes)}): mention these files or their folder in the report, "
            f"e.g. {', '.join(unreported_changes[:5])}."
        )
    if verdict == "NO_CLAIMS_FOUND":
        action_items.append("No commits or file paths found: list the branch commits and changed file paths.")
    if likely_transferred_commits:
        shas = ", ".join(c["claimed"] for c in likely_transferred_commits[:5])
        action_items.append(
            f"Likely transferred commit(s) ({shas}): patch differs from `{target_ref}` (matched by subject only); confirm manually."
        )

    return {
        "ok": True,
        "repo_path": str(repo),
        "config_source": cfg.source,
        "report_path": self_rel or str(report),
        "branch": target_branch,
        "branch_source": branch_source,
        "base_ref": branch_base,
        "scope_reliable": scope_reliable,
        "warnings": warnings,
        "comparison_scope": comparison_scope,
        "verdict": verdict,
        "action_items": action_items,
        "summary": {
            "commits_claimed": len(claimed_commits),
            "commits_valid": len(valid_commits),
            "commits_missing": len(missing_commits),
            "commits_off_head": len(off_head_commits),
            "commits_transferred": len(transferred_commits),
            "commits_likely_transferred": len(likely_transferred_commits),
            "files_claimed": len(claimed_paths),
            "files_verified": len(files_verified),
            "files_not_touched": len(files_not_touched),
            "files_read_only_skipped": files_read_only_skipped,
            "unreported_changes": len(unreported_changes),
            "unreported_ignored": len(unreported_ignored),
        },
        "commits": commit_results,
        "files_verified": files_verified,
        "files_not_touched": files_not_touched,
        "unreported_changes": unreported_changes,
    }
