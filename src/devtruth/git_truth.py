"""Deterministic reading of Git state, worktrees, branches and mechanical conflicts.

Strictly read-only: it never changes the working tree, makes commits or writes
objects into `.git/objects` of the observed repository (`git merge-tree --write-tree`
uses a temporary `GIT_OBJECT_DIRECTORY` with `objects/info/alternates`).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import functools
import hashlib
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

MIN_GIT_VERSION = (2, 38)
_VERSION_RE = re.compile(r"git version (\d+)\.(\d+)")
_OID_RE = re.compile(r"^[0-9a-f]{40,64}$")
_MESSAGE_RE = re.compile(
    r"^(?:Auto-merging\s|CONFLICT\s*\(|Merge conflict\b|(?:error|warning|hint|fatal):)",
    re.IGNORECASE,
)


def run_git(repo_path: Path, args: list[str], timeout: int = 15,
            exact_names: bool = False) -> tuple[bool, str, str | None]:
    """Run a git command and return (success, stdout, stderr). Errors are never swallowed.

    Bytes that are not UTF-8 become replacement characters, which can be shown but no longer name a file.
    Pass `exact_names=True` where the output is used to open files.
    """
    try:
        result = subprocess.run(
            ["git", "-c", "core.quotePath=false", *args],  # file names as they are, not as octal escapes
            cwd=str(repo_path),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="surrogateescape" if exact_names else "replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, "", f"git {args[0]} could not be started: {exc}"
    if result.returncode != 0:
        err = (result.stderr or "").strip() or f"git {args[0]} exit {result.returncode}"
        return False, result.stdout or "", err
    return True, result.stdout or "", None


def git_version() -> tuple[int, int] | None:
    """Return the git version as (major, minor), or None if git is not available."""
    try:
        result = subprocess.run(
            ["git", "--version"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    match = _VERSION_RE.search(result.stdout or "")
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def parse_porcelain_v2(raw: str) -> tuple[list[str], list[str]]:
    """Parse `git status --porcelain=v2 -z -uall`.

    Records are NUL-separated (paths with spaces and unicode characters stay exact):
    - `1` (8 fixed fields + path): ordinary change
    - `2` (9 fixed fields + path + NUL orig_path): rename/copy
    - `u` (10 fixed fields + path): merge conflict
    - `? <path>`: untracked
    - `! <path>`: ignored (skipped)
    """
    changed: list[str] = []
    untracked: list[str] = []
    if not raw:
        return changed, untracked

    entries = raw.split("\0")
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if not entry:
            continue
        kind = entry[0]
        if kind == "?":
            path = entry[2:] if len(entry) > 2 else ""
            if path:
                untracked.append(path)
            continue
        if kind == "!":
            continue

        if kind == "1":
            parts = entry.split(" ", 8)
            path = parts[8] if len(parts) > 8 else ""
        elif kind == "2":
            parts = entry.split(" ", 9)
            path = parts[9] if len(parts) > 9 else ""
            if index < len(entries):
                index += 1  # skip the original path of a rename/copy record
        elif kind == "u":
            parts = entry.split(" ", 10)
            path = parts[10] if len(parts) > 10 else ""
        else:
            continue

        if path:
            changed.append(path)
    return changed, untracked


def _line_ending_only(repo_path: Path, status_raw: str) -> set[str]:
    """Modified files whose only difference, staged and unstaged, is CRLF vs LF.

    Only plain modifications with an unchanged file mode qualify. If Git cannot tell, nothing is set apart.
    """
    candidates: set[str] = set()
    for entry in status_raw.split("\0"):
        parts = entry.split(" ", 8)
        if (len(parts) == 9 and parts[0] == "1" and set(parts[1]) <= {"M", "."}
                and parts[2].startswith("N") and parts[3] == parts[4] == parts[5]):
            candidates.add(parts[8])
    if not candidates:
        return candidates
    for scope in ([], ["--cached"]):  # working tree against index, index against HEAD
        ok, out, _ = run_git(
            repo_path,
            ["diff", *scope, "--numstat", "-z", "--no-renames", "--no-ext-diff", "--no-textconv", "--ignore-cr-at-eol"],
            exact_names=True,
        )
        if not ok:
            return set()
        for record in out.split("\0"):
            fields = record.split("\t", 2)
            if len(fields) == 3 and fields[:2] != ["0", "0"]:
                candidates.discard(fields[2])
    return candidates


@dataclass
class GitState:
    """Deterministic snapshot of the state of one Git working directory."""

    repo_path: str
    commit_sha: str | None = None
    branch: str | None = None
    is_dirty: bool = False
    changed_files: list[str] = field(default_factory=list)
    untracked_files: list[str] = field(default_factory=list)
    eol_only_files: list[str] = field(default_factory=list)  # differ only in line endings; not in changed_files
    head_subject: str | None = None
    head_author: str | None = None
    head_age_seconds: int | None = None
    observed_at: str = ""
    observation_ok: bool = True
    observation_error: str | None = None

    @property
    def short_sha(self) -> str:
        return self.commit_sha[:8] if self.commit_sha else "—"

    def fingerprint(self) -> str:
        """SHA-256 fingerprint of the current state (HEAD + branch + sorted changes + diff hash)."""
        payload = "\n".join(
            [
                "ok" if self.observation_ok else "failed",
                str(self.commit_sha or ""),
                str(self.branch or ""),
                "|".join(sorted(self.changed_files)),
                "|".join(sorted(self.untracked_files)),
            ]
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_path": self.repo_path,
            "commit_sha": self.commit_sha,
            "short_sha": self.short_sha,
            "branch": self.branch,
            "is_dirty": self.is_dirty,
            "changed_files": self.changed_files,
            "untracked_files": self.untracked_files,
            "eol_only_files": self.eol_only_files,
            "dirty_count": len(self.changed_files) + len(self.untracked_files),
            "head_subject": self.head_subject,
            "head_author": self.head_author,
            "head_age_seconds": self.head_age_seconds,
            "observed_at": self.observed_at,
            "observation_ok": self.observation_ok,
            "observation_error": self.observation_error,
            "fingerprint": self.fingerprint(),
        }


def compute_working_tree_fingerprint(repo_path: Path, state: GitState) -> str:
    """Stricter fingerprint for the `verify` stamp: also includes the real content of dirty/untracked files.

    If a file was already dirty before the test and was changed again afterwards, the plain
    list of paths would stay the same, but the SHA-256 of the content catches the change immediately.
    """
    if not state.observation_ok:
        return state.fingerprint()

    h = hashlib.sha256()
    h.update(state.fingerprint().encode("utf-8"))
    ok, out, _ = run_git(repo_path, ["status", "--porcelain=v2", "-z", "-uall"], exact_names=True)
    changed, untracked = parse_porcelain_v2(out) if ok else (state.changed_files, state.untracked_files)
    for rel in sorted(set(changed) | set(untracked)):
        h.update(b"\0")
        h.update(rel.encode("utf-8", "surrogateescape"))
        full = repo_path / rel
        if full.is_file():
            try:
                h.update(full.read_bytes())
            except OSError:
                h.update(b"<unreadable>")
        else:
            h.update(b"<deleted-or-dir>")
    return h.hexdigest()


def read_git_state(repo_path: Path) -> GitState:
    """Read the current Git state of one working tree; a failure gives observation_ok=False."""
    resolved = repo_path.resolve()
    state = GitState(
        repo_path=str(resolved),
        observed_at=datetime.now(tz=UTC).isoformat(),
    )
    if not resolved.exists():
        state.observation_ok = False
        state.observation_error = f"Directory does not exist: {resolved}"
        return state

    ok_sha, sha_out, sha_err = run_git(resolved, ["rev-parse", "HEAD"])
    ok_branch, branch_out, branch_err = run_git(resolved, ["branch", "--show-current"])
    ok_status, status_out, status_err = run_git(
        resolved, ["status", "--porcelain=v2", "-z", "-uall"], exact_names=True
    )

    if not (ok_sha and ok_branch and ok_status):
        state.observation_ok = False
        state.observation_error = sha_err or branch_err or status_err or "git is not available"
        return state

    state.commit_sha = sha_out.strip() or None
    state.branch = branch_out.strip() or None
    changed, untracked = parse_porcelain_v2(status_out)
    eol_only = _line_ending_only(resolved, status_out)
    shown = {p: p.encode("utf-8", "surrogateescape").decode("utf-8", "replace") for p in [*changed, *untracked]}
    state.changed_files = [shown[p] for p in changed if p not in eol_only]
    state.eol_only_files = [shown[p] for p in changed if p in eol_only]
    untracked = [shown[p] for p in untracked]
    # the tool's own files (config, traces) are not work of the project; a committed one that changes still shows
    state.untracked_files = [p for p in untracked if not p.startswith(".devtruth/")]
    state.is_dirty = bool(state.changed_files or state.untracked_files)

    ok_log, log_out, _ = run_git(resolved, ["log", "-1", "--format=%s%x00%an%x00%ct"])
    if ok_log and log_out.strip():
        parts = log_out.strip().split("\x00")
        if len(parts) >= 3:
            state.head_subject = parts[0]
            state.head_author = parts[1]
            try:
                state.head_age_seconds = max(0, int(datetime.now(tz=UTC).timestamp()) - int(parts[2]))
            except ValueError:
                state.head_age_seconds = None
    return state


@dataclass(frozen=True)
class MergeProbeResult:
    """Mechanical result of the `git merge-tree --write-tree` probe."""

    outcome: str  # NO_CONFLICT | CONFLICT | UNKNOWN | NOT_APPLICABLE
    conflicted_paths: tuple[str, ...] = ()
    detail: str | None = None
    git_version: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "conflicted_paths": list(self.conflicted_paths),
            "detail": self.detail,
            "git_version": self.git_version,
        }


@functools.lru_cache(maxsize=64)
def _objects_dir(repo: Path) -> str:
    ok, out, _ = run_git(repo, ["rev-parse", "--git-path", "objects"], timeout=10)
    if ok and out.strip():
        candidate = Path(out.strip())
        if not candidate.is_absolute():
            candidate = repo / candidate
        return candidate.resolve().as_posix()
    return (repo / ".git" / "objects").resolve().as_posix()


def probe_merge(repo_path: Path, branch_a: str, branch_b: str) -> MergeProbeResult:
    """Strictly read-only conflict check between two branches."""
    if branch_a == branch_b:
        return MergeProbeResult("NOT_APPLICABLE", detail="same branch")

    version = git_version()
    if version is None:
        return MergeProbeResult("UNKNOWN", detail="git is not available")

    version_text = f"{version[0]}.{version[1]}"
    if version < MIN_GIT_VERSION:
        return MergeProbeResult(
            "UNKNOWN",
            detail=f"git {version_text} < 2.38 (merge-tree --write-tree is not supported)",
            git_version=version_text,
        )

    repo = repo_path.resolve()
    if not repo.exists():
        return MergeProbeResult("UNKNOWN", detail=f"repo does not exist: {repo}", git_version=version_text)

    try:
        with tempfile.TemporaryDirectory(prefix="devtruth-merge-") as object_dir:
            alternate = _objects_dir(repo)
            info_dir = Path(object_dir) / "info"
            info_dir.mkdir(parents=True, exist_ok=True)
            (info_dir / "alternates").write_text(f"{alternate}\n", encoding="utf-8", newline="\n")
            env = {**os.environ, "GIT_OBJECT_DIRECTORY": object_dir}
            result = subprocess.run(
                [
                    "git",
                    "-C",
                    str(repo),
                    "merge-tree",
                    "--write-tree",
                    "--name-only",
                    branch_a,
                    branch_b,
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                check=False,
                env=env,
            )
    except (OSError, subprocess.SubprocessError) as exc:
        return MergeProbeResult("UNKNOWN", detail=f"merge-tree error: {exc}", git_version=version_text)

    stdout = result.stdout or ""
    stderr = (result.stderr or "").strip()
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]

    if result.returncode == 0:
        return MergeProbeResult("NO_CONFLICT", git_version=version_text)

    if not lines or not _OID_RE.match(lines[0]) or result.returncode != 1:
        return MergeProbeResult(
            "UNKNOWN",
            detail=stderr or f"git merge-tree exit {result.returncode}",
            git_version=version_text,
        )

    paths = tuple(dict.fromkeys(line for line in lines[1:] if not _MESSAGE_RE.match(line)))
    return MergeProbeResult("CONFLICT", conflicted_paths=paths, git_version=version_text)


def detect_default_branch(repo_path: Path) -> str | None:
    """Detect the main branch: origin/HEAD -> main -> master -> current branch."""
    ok, out, _ = run_git(repo_path, ["symbolic-ref", "--short", "refs/remotes/origin/HEAD"])
    if ok and out.strip():
        candidate = out.strip().removeprefix("origin/")
        ok_ref, _, _ = run_git(repo_path, ["rev-parse", "--verify", f"refs/heads/{candidate}"])
        if ok_ref:
            return candidate
    for name in ("main", "master"):
        ok_ref, _, _ = run_git(repo_path, ["rev-parse", "--verify", f"refs/heads/{name}"])
        if ok_ref:
            return name
    ok_cur, cur_out, _ = run_git(repo_path, ["branch", "--show-current"])
    if ok_cur and cur_out.strip():
        return cur_out.strip()
    return None


def list_worktrees(
    repo_path: Path,
    default_branch: str | None,
    limit: int | None = 15,
    only: set[str] | None = None,
) -> dict[str, Any]:
    """List active Git worktrees with live status and a merge-tree check.

    For repositories with hundreds of worktrees it skips `prunable` entries and by
    default checks the current worktree + the `limit` most recently changed.
    """
    ok, out, _ = run_git(repo_path, ["worktree", "list", "--porcelain"])
    if not ok or not out.strip():
        return {"items": [], "total_count": 0, "prunable_count": 0, "truncated": False}

    resolved_primary = repo_path.resolve()
    raw_blocks = out.strip().split("\n\n")
    candidates: list[tuple[bool, float, Path]] = []
    prunable_count = 0

    for block in raw_blocks:
        wt_path: Path | None = None
        is_bare = False
        is_prunable = False
        wt_branch: str | None = None
        for line in block.splitlines():
            if line.startswith("branch refs/heads/"):
                wt_branch = line.removeprefix("branch refs/heads/").strip()
            if line.startswith("worktree "):
                wt_path = Path(line.removeprefix("worktree ").strip())
            elif line.strip() == "bare":
                is_bare = True
            elif line.startswith("prunable"):
                is_prunable = True
        if wt_path is None or is_bare:
            continue
        if only is not None and wt_branch not in only:
            continue
        if is_prunable or not wt_path.exists():
            prunable_count += 1
            continue
        is_primary = wt_path.resolve() == resolved_primary
        try:
            mtime = wt_path.stat().st_mtime
        except OSError:
            mtime = 0.0
        candidates.append((is_primary, mtime, wt_path))

    # Primary worktree always first, the rest by recency (newest first)
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    total_active = len(candidates)
    selected = candidates if limit is None else candidates[:limit]
    truncated = len(selected) < total_active

    def _inspect_wt(wt_path: Path) -> dict[str, Any]:
        state = read_git_state(wt_path)
        merge_result: MergeProbeResult | None = None
        if default_branch and state.branch and state.observation_ok:
            merge_result = probe_merge(wt_path, default_branch, state.branch)
        return {
            "path": str(wt_path),
            "state": state.to_dict(),
            "merge_vs_default": merge_result.to_dict() if merge_result else None,
        }

    with ThreadPoolExecutor(max_workers=8) as pool:
        items = list(pool.map(_inspect_wt, [wt for _, _, wt in selected]))

    return {
        "items": items,
        "total_count": total_active,
        "prunable_count": prunable_count,
        "truncated": truncated,
    }


def list_local_branches(
    repo_path: Path,
    default_branch: str | None,
    current_branch: str | None = None,
    limit: int | None = 15,
    only: set[str] | None = None,
) -> dict[str, Any]:
    """List the most recent local branches with ahead/behind and a mechanical merge-tree status."""
    ok, out, _ = run_git(
        repo_path,
        [
            "for-each-ref",
            "--sort=-committerdate",
            "--format=%(refname:short)%00%(objectname:short)%00%(subject)%00%(committerdate:unix)",
            "refs/heads",
        ],
    )
    if not ok or not out.strip():
        return {"items": [], "total_count": 0, "truncated": False}

    parsed_rows: list[tuple[str, str, str, str]] = []
    for line in out.splitlines():
        if not line.strip():
            continue
        parts = line.split("\x00")
        if len(parts) >= 4:
            parsed_rows.append((parts[0], parts[1], parts[2], parts[3]))

    if only is not None:
        parsed_rows = [row for row in parsed_rows if row[0] in only]
    total_count = len(parsed_rows)
    if limit is not None and total_count > limit:
        selected = list(parsed_rows[:limit])
        selected_names = {row[0] for row in selected}
        for pinned in (default_branch, current_branch):
            if pinned and pinned not in selected_names:
                for row in parsed_rows:
                    if row[0] == pinned:
                        selected.append(row)
                        selected_names.add(pinned)
                        break
        truncated = True
    else:
        selected = parsed_rows
        truncated = False

    now_ts = int(datetime.now(tz=UTC).timestamp())

    def _inspect_branch(row: tuple[str, str, str, str]) -> dict[str, Any]:
        name, short_sha, subject, ts_str = row
        try:
            age_seconds: int | None = max(0, now_ts - int(ts_str))
        except ValueError:
            age_seconds = None

        ahead = 0
        behind = 0
        merge_info: dict[str, Any] | None = None
        if default_branch and name != default_branch:
            ok_ab, ab_out, _ = run_git(
                repo_path, ["rev-list", "--left-right", "--count", f"{default_branch}...{name}"]
            )
            if ok_ab and ab_out.strip():
                nums = ab_out.strip().split()
                if len(nums) == 2:
                    behind, ahead = int(nums[0]), int(nums[1])
            merge_info = probe_merge(repo_path, default_branch, name).to_dict()
        elif default_branch and name == default_branch:
            merge_info = MergeProbeResult("NOT_APPLICABLE", detail="main branch").to_dict()

        return {
            "name": name,
            "short_sha": short_sha,
            "subject": subject,
            "age_seconds": age_seconds,
            "ahead": ahead,
            "behind": behind,
            "is_default": name == default_branch,
            "merge_vs_default": merge_info,
        }

    with ThreadPoolExecutor(max_workers=8) as pool:
        items = list(pool.map(_inspect_branch, selected))

    return {
        "items": items,
        "total_count": total_count,
        "truncated": truncated,
    }


def list_recent_commits(repo_path: Path, limit: int = 10) -> list[dict[str, Any]]:
    """The last N commits on the current HEAD with the number of changed files."""
    ok, out, _ = run_git(
        repo_path,
        [
            "log",
            f"-n{limit}",
            "--format=%H%x00%h%x00%an%x00%ct%x00%s",
        ],
    )
    if not ok or not out.strip():
        return []

    now_ts = int(datetime.now(tz=UTC).timestamp())
    commits: list[dict[str, Any]] = []
    for line in out.splitlines():
        parts = line.split("\x00")
        if len(parts) < 5:
            continue
        sha, short_sha, author, ts_str, subject = parts[0], parts[1], parts[2], parts[3], parts[4]
        try:
            age_seconds: int | None = max(0, now_ts - int(ts_str))
        except ValueError:
            age_seconds = None
        commits.append(
            {
                "sha": sha,
                "short_sha": short_sha,
                "author": author,
                "age_seconds": age_seconds,
                "subject": subject,
            }
        )
    return commits


def list_markdown_reports(repo_path: Path, limit: int = 40) -> list[str]:
    """Find recent Markdown reports in the repo (agent_reports/, docs/) for quick selection in the UI."""
    candidates: list[tuple[float, str]] = []
    for folder_name in ("agent_reports", "docs/agent-tasks", "reports"):
        folder = repo_path / folder_name
        if not folder.is_dir():
            continue
        for md in folder.rglob("*.md"):
            if md.is_file():
                try:
                    mtime = md.stat().st_mtime
                except OSError:
                    continue
                candidates.append((mtime, md.relative_to(repo_path).as_posix()))
    candidates.sort(key=lambda item: item[0], reverse=True)
    return [rel for _, rel in candidates[:limit]]


TRANSFER_SUBJECT_WINDOW = 200


def is_branch_ref(repo_path: Path, ref: str | None) -> bool:
    """True if `ref` resolves to a local or remote-tracking branch name (not a bare SHA)."""
    if not ref or _OID_RE.match(ref):
        return False
    for prefix in ("refs/heads/", "refs/remotes/"):
        ok, _, _ = run_git(repo_path, ["rev-parse", "--verify", "--quiet", f"{prefix}{ref}"])
        if ok:
            return True
    return False


def find_worktree_for_branch(repo_path: Path, branch: str) -> Path | None:
    """Return the active worktree directory checked out on `branch`, or None."""
    ok, out, _ = run_git(repo_path, ["worktree", "list", "--porcelain"])
    if not ok or not out.strip():
        return None
    target_ref = f"branch refs/heads/{branch}"
    for block in out.strip().split("\n\n"):
        wt_path: Path | None = None
        wt_branch: str | None = None
        is_prunable = False
        for line in block.splitlines():
            if line.startswith("worktree "):
                wt_path = Path(line.removeprefix("worktree ").strip())
            elif line.strip() == target_ref:
                wt_branch = branch
            elif line.startswith("prunable"):
                is_prunable = True
        if wt_branch == branch and wt_path is not None and not is_prunable and wt_path.exists():
            return wt_path
    return None


def _compute_patch_ids(repo_path: Path, git_args: list[str], timeout: int = 30) -> dict[str, str]:
    """Compute {patch_id: commit_sha} using `git <git_args> | git patch-id --stable` (no shell)."""
    try:
        log_proc = subprocess.Popen(
            ["git", *git_args],
            cwd=str(repo_path),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        assert log_proc.stdout is not None
        pid_proc = subprocess.run(
            ["git", "patch-id", "--stable"],
            stdin=log_proc.stdout,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        log_proc.stdout.close()
        log_proc.wait(timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return {}
    if pid_proc.returncode != 0 or not pid_proc.stdout:
        return {}
    mapping: dict[str, str] = {}
    for line in pid_proc.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            patch_id, sha = parts[0], parts[1]
            mapping.setdefault(patch_id, sha)
    return mapping


def _short_id(sha: str | None) -> str | None:
    if not sha:
        return None
    return sha[:9] if len(sha) > 9 else sha


class TransferCache:
    """Per-run cache for patch-id and subject indices on integration branches."""

    def __init__(self, subject_window: int = TRANSFER_SUBJECT_WINDOW) -> None:
        self.subject_window = subject_window
        self._patch_maps: dict[tuple[str, str], dict[str, str]] = {}
        self._subject_maps: dict[tuple[str, str], dict[str, str]] = {}
        self._commit_pids: dict[tuple[str, str], str | None] = {}
        self._branch_results: dict[tuple[str, str, str], dict[str, Any]] = {}

    def patch_map(self, repo_path: Path, ref: str) -> dict[str, str]:
        key = (str(repo_path.resolve()), ref)
        if key not in self._patch_maps:
            self._patch_maps[key] = _compute_patch_ids(
                repo_path,
                ["log", f"-n{self.subject_window}", "--no-merges", "-p", ref],
            )
        return self._patch_maps[key]

    def subject_map(self, repo_path: Path, ref: str) -> dict[str, str]:
        key = (str(repo_path.resolve()), ref)
        if key not in self._subject_maps:
            ok, out, _ = run_git(
                repo_path,
                ["log", f"-n{self.subject_window}", "--no-merges", "--format=%H%x00%s", ref],
                timeout=15,
            )
            mapping: dict[str, str] = {}
            if ok and out:
                for line in out.splitlines():
                    parts = line.split("\x00", 1)
                    if len(parts) == 2:
                        sha, subj = parts[0].strip(), parts[1].strip()
                        if subj:
                            mapping.setdefault(subj, sha)
            self._subject_maps[key] = mapping
        return self._subject_maps[key]

    def commit_patch_ids(self, repo_path: Path, shas: list[str]) -> dict[str, str | None]:
        repo_key = str(repo_path.resolve())
        missing = [s for s in shas if (repo_key, s) not in self._commit_pids]
        if missing:
            raw = _compute_patch_ids(repo_path, ["show", "--no-merges", "-p", *missing])
            by_sha = {sha: pid for pid, sha in raw.items()}
            for s in missing:
                self._commit_pids[(repo_key, s)] = by_sha.get(s)
        return {s: self._commit_pids[(repo_key, s)] for s in shas}


def branch_transfer_status(
    repo_path: Path,
    integration_ref: str | None,
    branch: str,
    cache: TransferCache | None = None,
) -> dict[str, Any]:
    """Check whether commits on `branch` were cherry-picked into `integration_ref`.

    Uses `git cherry <integration_ref> <branch>` for exact patch equivalence (`-`),
    and falls back to exact single-line subject match within the recent window for
    commits that may have had manual conflict resolution (`likely_transferred`).
    """
    empty: dict[str, Any] = {
        "state": "none",
        "transferred": 0,
        "likely": 0,
        "pending": 0,
        "integration_ref": integration_ref,
        "matched": [],
    }
    if not integration_ref or integration_ref == branch:
        return empty

    c = cache if cache is not None else TransferCache()
    cache_key = (str(repo_path.resolve()), integration_ref, branch)
    if cache_key in c._branch_results:
        return c._branch_results[cache_key]

    ok, out, _ = run_git(repo_path, ["cherry", integration_ref, branch], timeout=20)
    if not ok or not out.strip():
        c._branch_results[cache_key] = empty
        return empty

    minus_shas: list[str] = []
    plus_shas: list[str] = []
    for line in out.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2:
            continue
        sign, sha = parts
        if sign == "-":
            minus_shas.append(sha)
        elif sign == "+":
            plus_shas.append(sha)

    matched: list[dict[str, Any]] = []
    if minus_shas:
        pmap = c.patch_map(repo_path, integration_ref)
        cpids = c.commit_patch_ids(repo_path, minus_shas)
        for sha in minus_shas:
            pid = cpids.get(sha)
            target = pmap.get(pid) if pid else None
            matched.append({"sha": _short_id(sha), "as": _short_id(target), "match": "patch"})

    likely = 0
    pending = 0
    if plus_shas:
        smap = c.subject_map(repo_path, integration_ref)
        ok_s, s_out, _ = run_git(
            repo_path, ["show", "-s", "--format=%H%x00%s", *plus_shas], timeout=15
        )
        subj_by_sha: dict[str, str] = {}
        if ok_s and s_out:
            for line in s_out.splitlines():
                parts = line.split("\x00", 1)
                if len(parts) == 2:
                    subj_by_sha[parts[0].strip()] = parts[1].strip()
        for sha in plus_shas:
            subj = subj_by_sha.get(sha, "")
            target = smap.get(subj) if subj else None
            if target:
                likely += 1
                matched.append({"sha": _short_id(sha), "as": _short_id(target), "match": "subject"})
            else:
                pending += 1

    transferred = len(minus_shas)
    total = transferred + likely + pending
    if total == 0:
        state = "none"
    elif transferred == total:
        state = "transferred"
    elif transferred == 0 and likely > 0 and pending == 0:
        state = "likely_transferred"
    elif transferred > 0 or likely > 0:
        state = "partial"
    else:
        state = "pending"

    result: dict[str, Any] = {
        "state": state,
        "transferred": transferred,
        "likely": likely,
        "pending": pending,
        "integration_ref": integration_ref,
        "matched": matched,
    }
    c._branch_results[cache_key] = result
    return result


def check_commit_transfer(
    repo_path: Path,
    target_ref: str,
    full_sha: str,
    subject: str | None = None,
    cache: TransferCache | None = None,
) -> dict[str, Any] | None:
    """Check if a single commit (not an ancestor of `target_ref`) was transferred into `target_ref`.

    Returns `{"match": "patch"|"subject", "as": short_sha|None}` or None.
    """
    c = cache if cache is not None else TransferCache()
    pmap = c.patch_map(repo_path, target_ref)
    pid = c.commit_patch_ids(repo_path, [full_sha]).get(full_sha)
    if pid and pid in pmap:
        return {"match": "patch", "as": _short_id(pmap[pid])}

    # Patch might be older than the cached window: ask git cherry for just this commit
    ok_p, _, _ = run_git(repo_path, ["rev-parse", "--verify", "--quiet", f"{full_sha}^"])
    if ok_p:
        ok_ch, ch_out, _ = run_git(repo_path, ["cherry", target_ref, full_sha, f"{full_sha}^"])
        if ok_ch and ch_out.strip().startswith("- "):
            return {"match": "patch", "as": None}

    subj = subject
    if subj is None:
        ok_s, s_out, _ = run_git(repo_path, ["show", "-s", "--format=%s", full_sha])
        subj = s_out.strip() if ok_s else ""
    if subj:
        smap = c.subject_map(repo_path, target_ref)
        if subj in smap:
            return {"match": "subject", "as": _short_id(smap[subj])}
    return None
