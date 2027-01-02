"""Summary for the developer: evidence packet -> chosen model (via CLI) -> summary check.

The tool itself holds no keys and calls no API. The model runs as a local program that is
fed the packet on stdin; the developer picks which one (`claude`, `codex` or a custom one from `models.json`).
The answer is checked mechanically: every claim must point to an existing fact `[F<n>]`,
and file names and commits that are not in the packet are flagged as invented.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from devtruth.report_audit import extract_claimed_commits, extract_claimed_paths

# Presets follow the `--help` of the installed CLIs; the model has no tools and cannot change files.
PRESETS: dict[str, dict[str, Any]] = {
    "claude": {
        "argv": ["claude", "-p", "--tools", "", "--no-session-persistence", "--disable-slash-commands"],
        "model_flag": "--model",
        "note": "Claude Code CLI, no tools, no session persistence",
    },
    "codex": {
        "argv": ["codex", "exec", "--sandbox", "read-only", "--skip-git-repo-check", "--ephemeral", "-"],
        "model_flag": "-m",
        "note": "Codex CLI, read-only sandbox, no session persistence",
    },
}

_SECTION_RE = re.compile(r"^\s*(?:#+\s*|\*\*)?\s*(Established|Agent claims|Not confirmed)", re.IGNORECASE)
_REF_RE = re.compile(r"\[F(\d+)\]|\[C\]")
_BULLET_RE = re.compile(r"^\s*(?:[-*•]|\d+\.)\s+\S")


@dataclass
class ModelSpec:
    name: str
    argv: list[str]
    model_flag: str | None
    note: str
    source: str


def _load_config(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def available_models(repo_path: Path) -> list[ModelSpec]:
    """Presets + `~/.config/devtruth/models.json` + `<repo>/.devtruth/models.json` (the later one wins)."""
    merged: dict[str, tuple[dict[str, Any], str]] = {k: (v, "preset") for k, v in PRESETS.items()}
    sources = [
        (Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "devtruth" / "models.json", "user"),
        (repo_path / ".devtruth" / "models.json", "repo"),
    ]
    for path, label in sources:
        for name, cfg in _load_config(path).items():
            argv = cfg.get("argv") if isinstance(cfg, dict) else None
            if isinstance(argv, list) and argv and all(isinstance(a, str) for a in argv):
                merged[name] = (cfg, label)
    return [
        ModelSpec(
            name=name,
            argv=list(cfg["argv"]),
            model_flag=cfg.get("model_flag"),
            note=str(cfg.get("note", "")),
            source=label,
        )
        for name, (cfg, label) in merged.items()
    ]


def resolve_model(repo_path: Path, spec: str) -> tuple[ModelSpec, list[str]]:
    """`claude` or `claude:model-name` -> (ModelSpec, complete argv)."""
    name, _, model_id = spec.partition(":")
    for m in available_models(repo_path):
        if m.name == name:
            argv = list(m.argv)
            if model_id:
                if not m.model_flag:
                    raise ValueError(f"Model `{name}` does not support choosing a model (no model_flag).")
                # insert before the final `-` if there is one, otherwise at the end
                at = len(argv) - 1 if argv[-1] == "-" else len(argv)
                argv[at:at] = [m.model_flag, model_id]
            return m, argv
    known = ", ".join(m.name for m in available_models(repo_path))
    raise ValueError(f"Unknown model `{name}`. Available: {known}.")


def is_installed(model: ModelSpec) -> bool:
    return shutil.which(model.argv[0]) is not None


def call_model(argv: list[str], package: str, timeout: int = 240) -> str:
    """Run the model as a subprocess: packet on stdin, answer from stdout. The working dir is an empty temporary one."""
    program = shutil.which(argv[0])  # the full name: on Windows many of these are `.cmd` files
    if program is None:
        raise RuntimeError(f"Program `{argv[0]}` is not installed or not in PATH.")
    with tempfile.TemporaryDirectory(prefix="devtruth-model-") as cwd:
        try:
            res = subprocess.run(
                [program, *argv[1:]], input=package, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout, cwd=cwd, check=False
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"The model did not answer within {timeout}s.") from exc
        except OSError as exc:
            raise RuntimeError(f"The model could not be started: {exc}") from exc
    if res.returncode != 0:
        tail = (res.stderr or res.stdout or "").strip()[-400:]
        raise RuntimeError(f"The model failed (exit {res.returncode}): {tail}")
    out = (res.stdout or "").strip()
    if not out:
        raise RuntimeError("The model returned no text.")
    return out


def validate_summary(summary: str, package: str) -> list[str]:
    """Mechanical check of the summary against the packet. An empty list means no objections."""
    problems: list[str] = []
    fact_ids = {int(n) for n in re.findall(r"^\[F(\d+)\]", package, flags=re.MULTILINE)}

    unknown = sorted({int(n) for n in re.findall(r"\[F(\d+)\]", summary)} - fact_ids)
    if "[C]" in summary and "## COMMITS ON THE BRANCH" not in package:
        problems.append("cites [C], but the packet has no commits section")
    if unknown:
        problems.append("cites facts that do not exist: " + ", ".join(f"[F{n}]" for n in unknown))

    section = None
    bare: list[str] = []
    for line in summary.splitlines():
        m = _SECTION_RE.match(line)
        if m:
            section = m.group(1).lower()
            continue
        if section == "established" and _BULLET_RE.match(line) and not _REF_RE.search(line):
            bare.append(line.strip()[:90])
    if bare:
        problems.append(f"{len(bare)} statements under 'Established' have no [F<n>] label, e.g.: {bare[0]}")
    if section is None or "established" not in summary.lower():
        problems.append("the 'Established' section is missing")

    for path in extract_claimed_paths(summary):
        if path not in package and path.split("/")[-1] not in package:
            problems.append(f"names a file that is not in the packet: {path}")
    for sha in extract_claimed_commits(summary):
        if sha not in package:
            problems.append(f"names a commit that is not in the packet: {sha}")
    return problems


def summarize(repo_path: Path, branch: str, spec: str, timeout: int = 240) -> dict[str, Any]:
    from devtruth.config import load_config
    from devtruth.evidence import build_evidence

    cfg = load_config(repo_path)
    model, argv = resolve_model(repo_path, spec)
    package = build_evidence(repo_path, branch)
    summary = call_model(argv, package, timeout=timeout)
    return {
        "config_source": cfg.source,
        "branch": branch,
        "model": spec,
        "summary": summary,
        "problems": validate_summary(summary, package),
        "package_chars": len(package),
    }
