"""Deterministic verification stamp tied to the exact HEAD + working tree content.

Stamps are kept outside the observed repository (`~/.cache/devtruth/stamps/`),
so the tool never leaves untracked files in the project or disturbs its Git
status. As soon as any file changes after verification ran, the stamp
automatically becomes `STALE`.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from devtruth.git_truth import GitState, compute_working_tree_fingerprint, read_git_state

MAX_OUTPUT_CHARS = 8000


def _stamp_dir() -> Path:
    override = os.environ.get("DEVTRUTH_STAMP_DIR")
    if override:
        return Path(override)
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg) if xdg else Path.home() / ".cache"
    return base / "devtruth" / "stamps"


def stamp_path_for_repo(repo_path: Path) -> Path:
    """Unique stamp path for a working directory (by absolute path)."""
    resolved = str(repo_path.resolve())
    digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:16]
    return _stamp_dir() / f"{digest}.json"


def run_verify_and_stamp(
    repo_path: Path,
    command: str,
    timeout: int = 600,
    cwd: Path | None = None,
) -> dict[str, Any]:
    """Run the verification command and record a deterministic stamp for the current code state."""
    resolved = repo_path.resolve()
    state_before = read_git_state(resolved)
    fp_before = compute_working_tree_fingerprint(resolved, state_before)

    started = time.monotonic()
    try:
        proc = subprocess.run(
            command,
            cwd=str(cwd or resolved),
            shell=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        exit_code = proc.returncode
        combined = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
        error_msg = None
    except subprocess.TimeoutExpired:
        exit_code = 124
        combined = ""
        error_msg = f"Command timed out after {timeout}s"
    except OSError as exc:
        exit_code = 127
        combined = ""
        error_msg = f"Command could not be started: {exc}"

    duration_s = round(time.monotonic() - started, 2)
    state_after = read_git_state(resolved)
    fp_after = compute_working_tree_fingerprint(resolved, state_after)

    tail = combined.strip()
    if len(tail) > MAX_OUTPUT_CHARS:
        tail = "... [truncated] ...\n" + tail[-MAX_OUTPUT_CHARS:]

    stamp: dict[str, Any] = {
        "repo_path": str(resolved),
        "command": command,
        "passed": exit_code == 0 and error_msg is None,
        "exit_code": exit_code,
        "error": error_msg,
        "duration_seconds": duration_s,
        "executed_at": datetime.now(tz=UTC).isoformat(),
        "commit_sha": state_after.commit_sha,
        "short_sha": state_after.short_sha,
        "branch": state_after.branch,
        "was_dirty": state_after.is_dirty,
        "tree_mutated_during_run": fp_before != fp_after,
        "working_tree_fingerprint": fp_after,
        "output_tail": tail,
    }

    target = stamp_path_for_repo(resolved)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(stamp, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return stamp


def read_verify_stamp(repo_path: Path, current_state: GitState | None = None) -> dict[str, Any]:
    """Read the latest stamp for the repo and judge whether it is FRESH, STALE or UNVERIFIED."""
    resolved = repo_path.resolve()
    target = stamp_path_for_repo(resolved)
    if not target.is_file():
        return {
            "freshness": "UNVERIFIED",
            "reason": "`devtruth verify` has not been run for this working directory yet.",
            "stamp": None,
        }

    try:
        stamp = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {
            "freshness": "UNKNOWN",
            "reason": f"The stamp is not readable: {exc}",
            "stamp": None,
        }

    state = current_state or read_git_state(resolved)
    if not state.observation_ok:
        return {
            "freshness": "UNKNOWN",
            "reason": f"Git state is not readable: {state.observation_error}",
            "stamp": stamp,
        }

    current_fp = compute_working_tree_fingerprint(resolved, state)
    recorded_fp = stamp.get("working_tree_fingerprint")
    if current_fp == recorded_fp:
        freshness = "FRESH_PASS" if stamp.get("passed") else "FRESH_FAIL"
        reason = "The code state is identical to the state at verification time."
    else:
        freshness = "STALE"
        if state.commit_sha != stamp.get("commit_sha"):
            reason = (
                f"HEAD changed since verification "
                f"({stamp.get('short_sha', '—')} → {state.short_sha})."
            )
        else:
            reason = "Files in the working tree were changed after verification."

    return {
        "freshness": freshness,
        "reason": reason,
        "stamp": stamp,
    }
