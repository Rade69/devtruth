"""Live agents from Herdr: which agent is running in which worktree (and therefore on which branch).

Uses ONLY `hc ls` (address, agent, working folder, state). It never reads a terminal screen and never sends
anything to agents: a screen is somebody else's text (secrets, instructions) and is not needed here. If `hc`
is missing or does not answer, the result is an empty list without an error, since this only supplements the overview.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

_PLAIN_SHELLS = {"zsh", "bash", "fish", "sh", "dash", "nu"}


def live_terminals(timeout: int = 5) -> list[dict[str, Any]]:
    """List of live terminals running agents (plain shells are left out)."""
    cmd = os.environ.get("DEVTRUTH_HC", "hc")
    program = shutil.which(cmd) or (cmd if Path(cmd).is_file() else None)
    if program is None:
        return []
    try:
        res = subprocess.run(
            [program, "ls", "--json"], capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, check=False, stdin=subprocess.DEVNULL
        )
        data = json.loads(res.stdout)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return []
    out = []
    for t in data.get("terminals", []) if isinstance(data, dict) else []:
        if not isinstance(t, dict) or t.get("state") != "live":
            continue
        agent = str(t.get("agent") or "")
        if not agent or agent in _PLAIN_SHELLS:
            continue
        out.append(
            {
                "address": str(t.get("address") or ""),
                "agent": agent,
                "status": str(t.get("status") or "unknown"),
                "cwd": str(t.get("cwd") or ""),
                "where": str(t.get("where") or ""),
            }
        )
    return out


def assign_to_worktrees(
    terminals: list[dict[str, Any]], worktree_paths: dict[str, str]
) -> dict[str, list[dict[str, Any]]]:
    """`worktree_paths`: branch -> path. A terminal belongs to the worktree with the longest prefix of its cwd."""
    resolved = {}
    for branch, path in worktree_paths.items():
        try:
            resolved[branch] = str(Path(path).resolve())
        except OSError:
            continue
    result: dict[str, list[dict[str, Any]]] = {}
    for t in terminals:
        try:
            cwd = str(Path(t["cwd"]).resolve())
        except OSError:
            continue
        best: tuple[int, str] | None = None
        for branch, root in resolved.items():
            if Path(cwd).is_relative_to(root):
                if best is None or len(root) > best[0]:
                    best = (len(root), branch)
        if best:
            result.setdefault(best[1], []).append(
                {k: t[k] for k in ("address", "agent", "status", "where")}
            )
    return result
