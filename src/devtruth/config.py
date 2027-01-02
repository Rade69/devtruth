"""Per-project configuration (`.devtruth/config.json`) and convention detection (`init`).

Everything is optional: without a file the defaults apply (matching the most common convention),
and `devtruth init` looks at the repo and proposes values that actually fit the project.
Lookup order: `DEVTRUTH_CONFIG`, then `<repo>/.devtruth/config.json`, then the main worktree's
`.devtruth/config.json` (only the configuration is inherited; traces and verify stamps stay per worktree).
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_KEY_PATTERN = r"\b((?:[A-Z][A-Z0-9]*-)+\d+[A-Z]?)\b"
DEFAULT_TEST_MARKERS = ["tests/", "test/", "__tests__/", ".test.", ".spec.", "Test.php", "_test.py", "test_"]
# Headings that carry rules (case-insensitive). Add words in your own language via `rule_sections`.
DEFAULT_RULE_SECTIONS = r"definition of done|\bdone\b|report|verification|rules|forbidden|never"
DEFAULT_REVIEW_FINDINGS_PATTERN = (
    r"(?P<critical>\d+)\s*(?:KRITI[ČC]N[OAIE]?|critical)\b[^\n]{0,40}?"
    r"(?P<important>\d+)\s*(?:VA[ŽZ]N[OAIE]?|important)\b[^\n]{0,40}?"
    r"(?P<minor>\d+)\s*(?:SITN[OAIE]?|minor)\b"
)
DEFAULT_IMPLEMENTER_PATTERN = r"^\s*Implementer:\s*([A-Za-z][\w-]*-\d+)"
DEFAULT_DIFF_RULES: list[dict[str, Any]] = [
    {
        "id": "secret-file",
        "target": "path",
        "pattern": r"(?:^|/)(?:\.env(?!\.example\b|\.(?:testing|dist|sample)\b)(?:\.[A-Za-z0-9_-]+)?|auth\.json)$",
        "severity": "block",
        "message": "Secret or local environment file (.env / auth.json) added to Git.",
    },
    {
        "id": "log-sensitive-var",
        "pattern": r"\bLog::\w+\([^;\n]*\$(?:[A-Za-z_]\w*)?(?:query|text|body)(?:[A-Za-z_]\w*)?",
        "severity": "warn",
        "message": "Log call includes a variable matching query/text/body (check for leaking user or document text).",
    },
    {
        "id": "destructive-command",
        "pattern": r"\b(?:migrate:fresh|app:flush-local|DROP\s+DATABASE)\b|git\s+push\s+--force\b|reset\s+--hard\b",
        "severity": "block",
        "message": "Destructive command or SQL statement added in diff.",
    },
    {
        "id": "iban-jib-in-tests",
        "pattern": r"(?<![0-9A-Za-z])(?:[A-Z]{2}\d{2}[0-9]{12,26}|\d{13})(?![0-9A-Za-z])",
        "paths": ["tests/*", "test/*", "*Test.php", "*_test.py", "*.spec.*", "*.test.*", "*fixtures/*", "*Fixtures/*"],
        "severity": "warn",
        "message": "Possible real IBAN or 13-digit JIB pattern added in tests or fixtures.",
    },
]
_VALID_DIFF_SEVERITIES = ("info", "warn", "block")
_VALID_RULE_SEVERITIES = ("warn", "block")
DEFAULT_READ_ONLY_WORDS = ["pušteno", "pročitano", "ran", "read", "referenced"]
_KNOWN_COMMIT_RULE_KEYS = {
    "severity", "max_subject_chars", "forbid_subject_patterns", "forbid_body_patterns",
    "single_line", "imperative_check", "imperative_exceptions",
}
_KNOWN_KEYS = {
    "default_branch", "base_branch", "task_globs", "report_globs", "task_key_pattern", "pr_draft_prefix",
    "test_markers", "rule_files", "rule_sections", "verify_cmd", "require_work_status",
    "risk_files_threshold", "risk_paths", "risk_exclude", "report_ignore_globs",
    "review_chain", "reviewers", "review_independent",
    "review_findings_pattern", "implementer_pattern", "diff_rules", "known_failures",
    "hide_transferred", "commit_rules", "owned_key_files", "owned_key_severity", "read_only_words",
    "summary_language", "branch_hint_words", "review_words", "test_result_globs", "test_claim_patterns",
    "prove_cmd", "prove_link", "prove_timeout", "prove_overlay_tests",
}


def matches_any_glob(path: str, patterns: list[str]) -> bool:
    """Match a repo-relative path against glob patterns (`*/X` also matches top-level `X`)."""
    norm = path.replace("\\", "/").lstrip("./")
    for pat in patterns:
        p = pat.replace("\\", "/").lstrip("./")
        if fnmatch.fnmatchcase(norm, p):
            return True
        if p.startswith("*/") and fnmatch.fnmatchcase(norm, p[2:]):
            return True
    return False


def branch_hint_re(words: list[str]) -> re.Pattern[str]:
    """Regex for text like "Branch `feature/x`" or "- **Grana:** `feature/x`"."""
    alt = "|".join(re.escape(w) for w in words) or "Branch"
    return re.compile(
        rf"(?:{alt})\s*\*{{0,2}}\s*:?\s*\*{{0,2}}\s*`([A-Za-z0-9._/-]+)`\*{{0,2}}",
        re.IGNORECASE,
    )


@dataclass
class ProjectConfig:
    default_branch: str | None = None
    base_branch: str | None = None
    task_globs: list[str] = field(default_factory=lambda: ["docs/agent-tasks/*.md", "agent_reports/*task-contract.md"])
    report_globs: list[str] = field(default_factory=lambda: ["agent_reports/**/*.md"])
    task_key_pattern: str = DEFAULT_KEY_PATTERN
    pr_draft_prefix: str | None = "PR-"
    test_markers: list[str] = field(default_factory=lambda: list(DEFAULT_TEST_MARKERS))
    rule_files: list[str] = field(default_factory=lambda: ["CLAUDE.md", "AGENTS.md"])
    rule_sections: str = DEFAULT_RULE_SECTIONS
    verify_cmd: str | None = None
    require_work_status: bool = False
    risk_files_threshold: int | None = None
    risk_paths: list[str] = field(default_factory=list)
    risk_exclude: list[str] = field(default_factory=list)
    report_ignore_globs: list[str] = field(default_factory=list)
    review_chain: list[str] = field(default_factory=list)
    reviewers: list[str] = field(default_factory=list)
    review_independent: bool = True
    review_findings_pattern: str = DEFAULT_REVIEW_FINDINGS_PATTERN
    implementer_pattern: str = DEFAULT_IMPLEMENTER_PATTERN
    diff_rules: list[dict[str, Any]] = field(default_factory=lambda: [dict(r) for r in DEFAULT_DIFF_RULES])
    known_failures: list[str] = field(default_factory=list)
    hide_transferred: bool = False
    commit_rules: dict[str, Any] | None = None
    owned_key_files: list[str] = field(default_factory=list)
    owned_key_severity: str = "warn"
    read_only_words: list[str] = field(default_factory=lambda: list(DEFAULT_READ_ONLY_WORDS))
    summary_language: str = "English"
    test_result_globs: list[str] = field(default_factory=list)
    test_claim_patterns: list[str] = field(default_factory=list)
    prove_cmd: str | None = None
    prove_link: list[str] = field(default_factory=list)
    prove_timeout: int = 1800
    prove_overlay_tests: bool = True
    branch_hint_words: list[str] = field(default_factory=lambda: ["Branch"])
    review_words: list[str] = field(default_factory=lambda: ["review"])
    source: str = "default"
    inherited_from: str | None = None

    @property
    def key_re(self) -> re.Pattern[str]:
        return re.compile(self.task_key_pattern, re.IGNORECASE)

    @property
    def effective_base_branch(self) -> str | None:
        return self.base_branch or self.default_branch

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("source", None)
        d.pop("inherited_from", None)
        return d


def find_main_worktree(repo: Path) -> Path | None:
    """Return the main worktree directory for `repo` (via Git), or None if unavailable or bare."""
    from devtruth.git_truth import run_git

    ok, out, _ = run_git(repo, ["worktree", "list", "--porcelain"], exact_names=True)
    if not ok or not out:
        return None
    wt_path: Path | None = None
    is_bare = False
    for line in out.splitlines():
        if not line.strip():
            if wt_path is not None:
                return None if is_bare else wt_path
            wt_path = None
            is_bare = False
            continue
        if line.startswith("worktree "):
            wt_path = Path(line.removeprefix("worktree ").removesuffix("\n"))
        elif line == "bare":
            is_bare = True
    if wt_path is not None:
        return None if is_bare else wt_path
    return None


def _resolve_config(repo: Path) -> tuple[Path | None, Path | None]:
    """Return (config_path, inherited_main_worktree)."""
    env = os.environ.get("DEVTRUTH_CONFIG")
    if env:
        return Path(env), None
    local = repo / ".devtruth" / "config.json"
    if local.is_file():
        return local, None
    if not (repo / ".git").is_dir():
        main_wt = find_main_worktree(repo)
        if main_wt is not None:
            try:
                if main_wt.resolve() != repo.resolve():
                    shared = main_wt / ".devtruth" / "config.json"
                    if shared.is_file():
                        return shared, main_wt
            except OSError:
                pass
    return None, None


def format_config_source(source: str | None) -> str:
    """One-line description of which config file was loaded."""
    if not source or source == "default":
        return "Config: none (using defaults)"
    return f"Config: {source}"


def load_config(repo: Path) -> ProjectConfig:
    cfg = ProjectConfig()
    path, inherited_from = _resolve_config(repo)
    if path is None:
        return cfg
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        return cfg
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path}: invalid JSON ({exc})") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: expected a JSON object")
    unknown = sorted(set(raw) - _KNOWN_KEYS)
    if unknown:
        raise ValueError(f"{path}: unknown fields: {', '.join(unknown)}")
    for key, value in raw.items():
        setattr(cfg, key, value)
    try:
        re.compile(cfg.task_key_pattern)
        re.compile(cfg.rule_sections)
        re.compile(cfg.review_findings_pattern)
        re.compile(cfg.implementer_pattern)
        for pat in cfg.reviewers:
            re.compile(pat)
        if not isinstance(cfg.diff_rules, list):
            raise ValueError(f"{path}: `diff_rules` must be a list")
        for idx, rule in enumerate(cfg.diff_rules):
            if not isinstance(rule, dict):
                raise ValueError(f"{path}: diff_rules[{idx}] must be an object")
            for req in ("id", "pattern", "severity", "message"):
                if req not in rule or not isinstance(rule[req], str) or not rule[req].strip():
                    raise ValueError(f"{path}: diff_rules[{idx}] missing valid `{req}`")
            if rule["severity"] not in _VALID_DIFF_SEVERITIES:
                raise ValueError(
                    f"{path}: diff_rules[{idx}].severity must be one of {_VALID_DIFF_SEVERITIES}"
                )
            if "target" in rule and rule["target"] not in ("line", "path"):
                raise ValueError(f"{path}: diff_rules[{idx}].target must be 'line' or 'path'")
            re.compile(rule["pattern"])
        if not isinstance(cfg.known_failures, list):
            raise ValueError(f"{path}: `known_failures` must be a list")
        if not isinstance(cfg.risk_exclude, list):
            raise ValueError(f"{path}: `risk_exclude` must be a list")
        if not isinstance(cfg.report_ignore_globs, list):
            raise ValueError(f"{path}: `report_ignore_globs` must be a list")
        if not isinstance(cfg.hide_transferred, bool):
            raise ValueError(f"{path}: `hide_transferred` must be a boolean")
        if cfg.commit_rules is not None:
            if not isinstance(cfg.commit_rules, dict):
                raise ValueError(f"{path}: `commit_rules` must be an object or null")
            unknown_cr = sorted(set(cfg.commit_rules) - _KNOWN_COMMIT_RULE_KEYS)
            if unknown_cr:
                raise ValueError(f"{path}: unknown commit_rules fields: {', '.join(unknown_cr)}")
            cr_sev = cfg.commit_rules.get("severity", "warn")
            if cr_sev not in _VALID_RULE_SEVERITIES:
                raise ValueError(f"{path}: commit_rules.severity must be one of {_VALID_RULE_SEVERITIES}")
            for pat_list_key in ("forbid_subject_patterns", "forbid_body_patterns"):
                raw_pats = cfg.commit_rules.get(pat_list_key) or []
                if not isinstance(raw_pats, list):
                    raise ValueError(f"{path}: commit_rules.{pat_list_key} must be a list")
                for p in raw_pats:
                    re.compile(p)
        if not isinstance(cfg.owned_key_files, list):
            raise ValueError(f"{path}: `owned_key_files` must be a list")
        if cfg.owned_key_severity not in _VALID_RULE_SEVERITIES:
            raise ValueError(f"{path}: `owned_key_severity` must be one of {_VALID_RULE_SEVERITIES}")
        if not isinstance(cfg.read_only_words, list):
            raise ValueError(f"{path}: `read_only_words` must be a list")
    except re.error as exc:
        raise ValueError(f"{path}: invalid regex ({exc})") from exc
    cfg.source = str(path)
    cfg.inherited_from = str(inherited_from) if inherited_from is not None else None
    return cfg


def _existing(repo: Path, candidates: list[str]) -> list[str]:
    return [c for c in candidates if any(p.is_file() for p in repo.glob(c))]


def detect_config(repo: Path) -> tuple[dict[str, Any], list[str]]:
    """Return (proposed configuration, notes) based on what actually exists in the repo."""
    from devtruth.git_truth import detect_default_branch, run_git

    notes: list[str] = []
    cfg: dict[str, Any] = {}

    default = detect_default_branch(repo)
    ok, out, _ = run_git(repo, ["for-each-ref", "--format=%(refname:short)", "refs/heads"])
    local = out.split() if ok else []
    if default:
        cfg["default_branch"] = default
        others = [b for b in ("dev", "develop", "main", "master") if b in local and b != default]
        if others:
            notes.append(
                f"the main branch is `{default}`, but {', '.join('`' + b + '`' for b in others)} also exist(s); "
                "if work is integrated into another one, set `default_branch`."
            )

    tasks = _existing(repo, [
        "docs/agent-tasks/*.md", "docs/tasks/*.md", "tasks/*.md", ".agent/tasks/*.md",
        "agent_reports/*task-contract*.md", "agent_reports/*task*.md", "docs/briefs/*.md",
    ])
    cfg["task_globs"] = tasks[:1] if tasks and not tasks[0].startswith("agent_reports") else tasks[:1] or []
    if not cfg["task_globs"]:
        notes.append("no task files found; `task_globs` stays empty (only Git and reports are used).")

    reports = _existing(repo, [
        "agent_reports/**/*.md", "docs/reports/**/*.md", "reports/**/*.md", ".agent/reports/**/*.md",
    ])
    # reports usually come after `init`: an empty list would keep ignoring them
    cfg["report_globs"] = reports[:1] or ProjectConfig().report_globs
    if not reports:
        notes.append(f"no agent reports found yet; they are expected in `{cfg['report_globs'][0]}`.")

    names = [
        re.sub(r"^\d{4}-\d{2}-\d{2}[-_]?", "", p.stem)
        for g in cfg["task_globs"] + cfg["report_globs"] for p in repo.glob(g) if p.is_file()
    ]
    combined = r"\b((?:[A-Z][A-Z0-9]*-)+\d+[A-Z]?|[A-Z]{1,3}\d{1,3})\b"
    # The key must tell tasks apart: pick the pattern with the most DISTINCT keys (the simplest one on a tie).
    best, best_distinct, best_hits = DEFAULT_KEY_PATTERN, 0, 0
    for pat in (r"\b(T-\d+[A-Z]?)\b", DEFAULT_KEY_PATTERN, r"\b([A-Z]{1,3}\d{1,3})\b", combined):
        keys = [m.group(1).upper() for n in names if (m := re.search(pat, n))]
        distinct = len(set(keys))
        if distinct > best_distinct:
            best, best_distinct, best_hits = pat, distinct, len(keys)
    best_hits = best_hits or 0
    cfg["task_key_pattern"] = best
    if names and best_hits < max(1, len(names) // 3):
        notes.append("the task key pattern matches file names poorly; check `task_key_pattern`.")

    status_files = 0
    for g in cfg["report_globs"]:
        for p in list(repo.glob(g))[:300]:
            try:
                if re.search(r"^work_status:", p.read_text(encoding="utf-8", errors="replace")[:800], re.MULTILINE):
                    status_files += 1
            except OSError:
                continue
    cfg["require_work_status"] = status_files >= 1
    rules = _existing(repo, [
        "CLAUDE.md", "AGENTS.md", ".cursorrules", ".github/copilot-instructions.md", "GEMINI.md", "CONVENTIONS.md",
    ])
    cfg["rule_files"] = rules
    if not rules:
        notes.append("no CLAUDE.md/AGENTS.md; the summary will not include project rules.")

    if (repo / "vendor" / "bin" / "pest").is_file() or (repo / "artisan").is_file():
        cfg["prove_cmd"] = "php ./vendor/bin/pest --log-junit {junit}"
        cfg["prove_link"] = ["vendor", "node_modules"]
        notes.append("`prove_cmd` is a guess (Pest); check it and `prove_link` (dependency folders linked into the clean copies).")
    elif (repo / "pyproject.toml").is_file():
        cfg["prove_cmd"] = f"{'python' if os.name == 'nt' else 'python3'} -m pytest -q --junitxml={{junit}}"
        notes.append("`prove_cmd` is a guess (pytest); check it and add `prove_link` if tests need installed dependencies.")
    elif (repo / "package.json").is_file():
        cfg["prove_cmd"] = "npx vitest run --reporter=junit --outputFile={junit}"
        cfg["prove_link"] = ["node_modules"]
        notes.append("`prove_cmd` is a guess (Vitest); check it. Jest users: `npx jest --reporters=jest-junit` with JEST_JUNIT_OUTPUT_FILE.")
    for cmd_file, cmd in (("artisan", "php artisan test"), ("pyproject.toml", "pytest -q"), ("package.json", "npm test"),
                          ("composer.json", "composer test"), ("Cargo.toml", "cargo test"), ("go.mod", "go test ./...")):
        if (repo / cmd_file).is_file():
            cfg["verify_cmd"] = cmd
            notes.append(f"`verify_cmd` is a guess from `{cmd_file}`: {cmd}. Check that it really tests what agents change.")
            break
    return cfg, notes


def agent_snippet(cfg: dict[str, Any]) -> str:
    verify = cfg.get("verify_cmd") or "<test command>"
    reports = (cfg.get("report_globs") or ["agent_reports/**/*.md"])[0].split("*")[0].rstrip("/") or "agent_reports"
    return f"""\
## Work verification (devtruth)

- Write the task report in `{reports}/` and list in it: commits, changed files with their full path,
  the command you ran and its outcome (exit code). Do not claim "done" without a command and its outcome.
- Before handing over, run `devtruth verify --cmd "{verify}"` and state the outcome in the report.
- If the task had acceptance criteria, state for each: met / not met / not checked.
- The developer sees the branch state and how the report matches Git with `devtruth evidence <branch>`.
"""
