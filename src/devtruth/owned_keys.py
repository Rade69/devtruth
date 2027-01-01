"""JSON owned-key safety check (`owned_key_files`, e.g. `lang/*.json`).

Compares keys added, removed, or modified relative to the base branch, and checks that
sibling JSON files in the same folder (e.g. `bs.json`, `en.json`, `hr.json`, `sr.json`)
add matching counts of keys. Strictly read-only.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from devtruth.config import matches_any_glob
from devtruth.git_truth import run_git


def _load_json_at_ref(repo_path: Path, ref: str, rel_path: str) -> dict[str, Any] | None:
    ok, out, _ = run_git(repo_path, ["show", f"{ref}:{rel_path}"])
    if not ok:
        return None
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def check_owned_key_diffs(
    file_pairs: dict[str, tuple[dict[str, Any], dict[str, Any]]],
    severity: str = "warn",
) -> list[dict[str, Any]]:
    """Pure checker over `{rel_path: (base_dict, head_dict)}`."""
    findings: list[dict[str, Any]] = []
    added_by_dir: dict[str, dict[str, set[str]]] = {}

    for rel_path in sorted(file_pairs):
        base_d, head_d = file_pairs[rel_path]
        removed = sorted(set(base_d) - set(head_d))
        changed = sorted(k for k in (set(base_d) & set(head_d)) if base_d[k] != head_d[k])
        added = set(head_d) - set(base_d)

        if removed:
            findings.append({
                "id": "removed-key",
                "severity": severity,
                "file": rel_path,
                "keys": removed[:20],
                "message": f"Removed {len(removed)} existing key(s): {', '.join(removed[:5])}.",
            })
        if changed:
            findings.append({
                "id": "changed-key",
                "severity": severity,
                "file": rel_path,
                "keys": changed[:20],
                "message": f"Modified value of {len(changed)} existing key(s): {', '.join(changed[:5])}.",
            })

        parent = rel_path.rsplit("/", 1)[0] if "/" in rel_path else ""
        added_by_dir.setdefault(parent, {})[rel_path] = added

    for parent, per_file in sorted(added_by_dir.items()):
        if len(per_file) < 2:
            continue
        counts = {f: len(ks) for f, ks in per_file.items()}
        if len(set(counts.values())) > 1:
            detail = ", ".join(f"{f.rsplit('/', 1)[-1]}: +{n}" for f, n in sorted(counts.items()))
            all_added = set().union(*per_file.values()) if per_file else set()
            missing_desc = []
            for f, ks in sorted(per_file.items()):
                miss = sorted(all_added - ks)
                if miss:
                    missing_desc.append(f"{f.rsplit('/', 1)[-1]} missing {miss[0]}")
            extra = f" ({'; '.join(missing_desc[:4])})" if missing_desc else ""
            findings.append({
                "id": "key-count-mismatch",
                "severity": severity,
                "file": f"{parent}/" if parent else "(root)",
                "keys": sorted(all_added)[:20],
                "message": f"Added key counts differ across sibling JSON files: {detail}{extra}.",
            })

    return findings


def scan_owned_key_files(
    repo_path: Path,
    base_ref: str | None,
    branch: str,
    globs: list[str],
    severity: str = "warn",
) -> list[dict[str, Any]]:
    """Compare JSON keys in `globs` between `base_ref` and `branch`."""
    if not globs or not base_ref or base_ref == branch:
        return []
    ok, out, _ = run_git(repo_path, ["diff", "--name-only", f"{base_ref}...{branch}"])
    if not ok or not out.strip():
        return []
    changed_json = [
        line.strip()
        for line in out.splitlines()
        if line.strip().endswith(".json") and matches_any_glob(line.strip(), globs)
    ]
    if not changed_json:
        return []

    # Compare with the point where the branch forked: keys added on the base later are not removals by the branch.
    ok_mb, mb_out, _ = run_git(repo_path, ["merge-base", base_ref, branch])
    fork = mb_out.strip() if ok_mb and mb_out.strip() else base_ref

    file_pairs: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    for rel in changed_json:
        head_d = _load_json_at_ref(repo_path, branch, rel)
        if head_d is None:
            continue
        base_d = _load_json_at_ref(repo_path, fork, rel) or {}
        file_pairs[rel] = (base_d, head_d)

    # Also include sibling JSON files in the same directories when checking key parity!
    parents = {rel.rsplit("/", 1)[0] for rel in changed_json if "/" in rel}
    for parent in parents:
        ok_ls, ls_out, _ = run_git(repo_path, ["ls-tree", "--name-only", f"{branch}:{parent}"])
        if not ok_ls or not ls_out.strip():
            continue
        for fname in ls_out.splitlines():
            fname = fname.strip()
            if not fname.endswith(".json"):
                continue
            rel = f"{parent}/{fname}"
            if rel in file_pairs or not matches_any_glob(rel, globs):
                continue
            # Sibling file was NOT modified on this branch, so added keys = 0
            head_d = _load_json_at_ref(repo_path, branch, rel)
            if head_d is not None:
                file_pairs[rel] = (head_d, head_d)

    return check_owned_key_diffs(file_pairs, severity=severity)
