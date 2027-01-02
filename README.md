# devtruth

A tool for developers who work with AI agents. It answers one question: **what did the agent actually do, and what does it only claim?**

`devtruth` reads what cannot lie (Git: branches, commits, diffs, conflicts), compares it with the agent's report and the task,
and shows the developer a clear overview per branch. Optionally, a model of your choice turns that into a short
plain-language summary, with a mechanical check that the summary does not invent facts.

- **No database and no external dependencies** (only Python 3.12+ and Git 2.38+).
- **Read-only.** It does not change your code, make commits, or send anything to your agents.
- **Works on any Git repository.** Without setup it uses Git alone; with `devtruth init` it adapts to your workflow
  (where tasks and reports live, how task keys look).

## Quick start

```bash
# 1. install (once)
git clone https://github.com/Rade69/devtruth.git && cd devtruth
uv tool install .            # or: pipx install .

# 2. inside any project
cd ~/some-project
devtruth                     # opens a web page with the branch overview (http://127.0.0.1:8765)
devtruth init                # optional: propose .devtruth/config.json for this project
```

Without installing: `PYTHONPATH=/path/to/devtruth/src python3 -m devtruth`.

Stop the web page with `Ctrl+C`. Another port: `devtruth ui --port 8766`.

## First check in five minutes
Your agent works on a branch and commits. Ask it to also commit a short report, `agent_reports/login.md`:

```markdown
# Login form

Branch: `feature/login`. Commit `1a2b3c4`.

Changed `src/login.py` and `tests/test_login.py`.
```

- Name the branch and the commits that did the work.
- A report or task file committed (or still uncommitted) on a branch is read from that branch's worktree.
- Commands work from any folder of the project; `verify` runs your command in the folder you are in.
- Give every file with its folder; a file in the project root is written `./README.md`.

Then run, inside the project:

```bash
devtruth check-report agent_reports/login.md   # does the report match Git?
devtruth verify --cmd "pytest -q"              # your own test command, with the branch checked out
devtruth gate feature/login                    # may it be merged? lists what is missing
```

`READY` needs all of it: a report that matches Git, proof that the tests ran and everything committed.
It means that no obstacle was found, not that the code is good. `devtruth init --suggest` prints instructions
you can paste into your agent's rules file.

## What you see for each branch
- **The real state from Git:** the branch's own commits above its true base, changed files, conflicts with the main branch
  (trial merge, nothing is written), uncommitted changes.
- **What the agent claims** (the report) and whether it matches Git: do the listed commits exist and are they on the branch,
  were the listed files really changed, what was not mentioned.
- **Card state:** needs attention, ready for review, in progress, merged, long-lived branch.
- **Size and risk from Git** (number of files and areas, sensitive paths, threshold) and a **review chain** (for example
  implementation -> reviewer A -> reviewer B) if you enable it in the configuration.
- **Live agents** if you use Herdr (`hc ls`); without it that row is simply not shown.
- **A model summary** (on demand: the button on a card, or `devtruth summarize`).

## What it does NOT do
- It does not judge whether a task is **done** or whether the code is good. It shows facts and disagreements; the decision is yours.
- It does not run tests (except the optional `devtruth verify`). It reads the traces that test runners leave behind; with no trace it says the result is not known.
- The model summary is an interpretation of facts, not a verdict. The mechanical check catches invented references, not wrong interpretation.

## Proof that tests were run (without running them again)

Test runners leave traces on disk, and `devtruth` only reads them: JUnit XML (`junit*.xml`, `.devtruth/junit*.xml`, `test-results/`, `build/test-results/`),
Vitest (`node_modules/.vite/vitest/**/results.json`), the PHPUnit/Pest result cache and the pytest cache. Each card shows
`FRESH_PASS`, `FRESH_FAIL`, `STALE` or no trace, with the number of tests and failures, and whether the trace mentions the test files the
branch changed.

- `FRESH`: no file in the worktree changed after the trace was written. Committing the code you just tested keeps it fresh.
- `STALE`: the code changed after the tests ran, so the result says nothing about the current code.
- A trace in which every test was skipped counts as no trace. `gate` also warns when no trace shows that a test file changed by the branch ran, even if a `verify` stamp passes.
- Files that Git ignores are not watched. If the tests depend on one (a local `.env`, generated code), changing it does not make the trace stale.
- Switching to another branch and back, `git stash` or `chmod` can make a trace `STALE` although the code is the same again. The trace does not record which content was tested, so the tool asks for a new run instead of guessing.
- A deleted file is found through the reflog. If the reflog no longer reaches back to the test run (expired or disabled), the trace is `STALE`. The reflog dates are trusted: a back-dated commit made after the reflog expired can hide a deletion.
- No trace is not a failure. It only means the tool cannot tell.

Honest limit: a file's modification time can be faked, and a partial run overwrites a full one. This is evidence that a runner wrote
results, not a proof. Add your own locations with `test_result_globs` (JUnit XML). Agents can leave a trace explicitly, e.g.
`pest --log-junit .devtruth/junit.xml` or `pytest --junitxml=.devtruth/junit.xml` (`.devtruth/` is per worktree and normally git-ignored,
so the trace belongs to exactly one branch and cannot be committed by accident).

## Claims about tests are checked, not believed

If a report says "all tests pass" or "12 passed", `devtruth` compares that sentence with the test traces and labels it:
`SUPPORTED` (a fresh trace agrees), `CONTRADICTED` (a fresh trace shows failures), `STALE_EVIDENCE` (code changed after the trace),
`COUNT_DIFFERS` (a different number of tests) or `UNPROVEN` (no trace at all). `CONTRADICTED` and `STALE_EVIDENCE` change the card
state; `UNPROVEN` is shown as a note because many projects leave no trace yet. For other languages add regexes with `test_claim_patterns`.

## Proof by comparison: `devtruth prove`

A trace says tests ran. It does not say the tests were any good. `devtruth prove <branch>` runs the project's test command twice,
once at the branch **base** and once at its **head**, and compares test by test:

- **fixed**: failed at the base, passes now (the test really caught the problem);
- **broken**: passed at the base, fails now (a regression);
- still failing, new passing, new failing, removed.

Test files the branch added or changed are copied onto the base, so a brand new test is judged against the old code
(`prove_overlay_tests`, on by default). Both states are exported with `git archive` into temporary folders, so your repository,
index and worktrees are not touched; uncommitted changes are not included (it says so).

Setup in `.devtruth/config.json` (`devtruth init` proposes a guess):

```json
{ "prove_cmd": "php ./vendor/bin/pest --log-junit {junit}", "prove_link": ["vendor"], "prove_timeout": 1800 }
```

`{junit}` is where the test command must write JUnit XML. `prove_link` lists dependency folders that are linked (or, for a Composer
`vendor/`, copied copy-on-write) into the temporary copies. For a single run on selected tests pass `--cmd`, e.g.
`devtruth prove feature/x --cmd "php ./vendor/bin/pest --log-junit {junit} tests/Feature/FooTest.php"`.

**This executes code.** It runs only on request (`devtruth prove`, or the "Prove" button after a confirmation), the command comes
from the project config or your own CLI argument and never from the web page, and there is **no sandbox**: the code runs on your machine with
your rights, with network access, exactly as when you run the tests yourself. The result says `isolated: false`. A head run that executes no test, or stops with an error and no failed test, proves nothing and is not a pass. A passing proof is
only as good as the tests: it shows these tests, in this environment, not that the change is correct.

## Commands

| command | what it does |
|---|---|
| `devtruth` / `devtruth ui` | web page for the project you are in |
| `devtruth brief` | the same overview in the terminal (`--json`, `--hide-transferred`) |
| `devtruth status` | state of the repo, worktrees, branches and conflicts |
| `devtruth check-report <file>` | check one Markdown report against its branch in Git (`--branch`, `--base`, `--exit-code`; recognizes cherry-picked commits) |
| `devtruth gate <T-NN\|branch>` | pre-transfer gate (`READY` / `TRANSFERRED` / `PARTIALLY_TRANSFERRED` / `READY_WITH_NOTES` / `NOT_READY`, exit `0`/`1`/`2`, `--all` (unmerged branches that have a task, a report or a worktree: all of them in a repository with up to 60 branches, otherwise the 30 most recent, and it says so; `--limit N` changes that), `--include-transferred`, `--json`) |
| `devtruth review-brief <T-NN\|branch>` | plain-text briefing packet for an independent reviewer (no model) |
| `devtruth evidence <branch>` | evidence packet for a branch (plain text: facts + task + report) |
| `devtruth summarize <branch> --model claude` | summary via the chosen model + mechanical check |
| `devtruth models` | models that `summarize` can call |
| `devtruth init [--write] [--suggest]` | propose (or write) the project configuration |
| `devtruth prove <branch>` | run the tests at the base and the head of a branch and compare them (executes code) |
| `devtruth verify --cmd "..."` | optional: run a command and record a stamp for exactly this code state |

All commands accept `--repo <path>` (default: the current folder).

## Configuration (`.devtruth/config.json`, everything optional)

`devtruth init --write` writes a proposal; correct it by hand. Examples are in `examples/`.

| field | meaning |
|---|---|
| `default_branch` | branch that work is integrated into (default: detected from Git) |
| `base_branch` | integration base branch used for "above base", conflict checks and cherry-pick transfer detection (default: `default_branch`) |
| `task_globs`, `report_globs` | where the task files and the agents' reports are (`[]` = do not use). By default tasks are `docs/agent-tasks/*.md` and `agent_reports/*task-contract.md` |
| `task_key_pattern` | regex for a task key in a file name/title (e.g. `T-433`, `V1-05A`) |
| `require_work_status` | require `work_status` in the report front matter |
| `rule_files`, `rule_sections` | files with project rules (e.g. `AGENTS.md`) and a regex of headings that go into the evidence packet |
| `risk_files_threshold`, `risk_paths`, `risk_exclude` | file-count threshold, sensitive paths (fnmatch), and excluded paths that never trigger risk |
| `report_ignore_globs` | globs excluded from the "report does not mention N of M files" warning (default: `[]`). Reviewers' reports are always excluded |
| `diff_rules` | list of `{id, pattern, paths?, target?, severity: info\|warn\|block, message}` checked on added diff lines / paths |
| `known_failures` | list of test names or glob patterns treated as known baseline failures (shown, not hidden; only new failures cause `FRESH_FAIL`) |
| `hide_transferred` | hide `TRANSFERRED` cards in `brief` by default (default: `false`; also `--hide-transferred`) |
| `commit_rules` | optional commit policy `{severity: warn\|block, max_subject_chars, forbid_subject_patterns, forbid_body_patterns, single_line, imperative_check, imperative_exceptions}` (disabled by default) |
| `owned_key_files`, `owned_key_severity` | glob list of JSON files (e.g. `["lang/*.json"]`) checked for removed/changed keys and sibling key-count parity (`warn` or `block`) |
| `read_only_words` | words marking a file mention in a report as read-only / command reference (default: `["pušteno", "pročitano", "ran", "read", "referenced"]`) |
| `review_chain` | e.g. `["claude", "codex"]`: who must review a risky task (a report of type `review`) |
| `reviewers` | regex list of qualifying reviewer agent names (e.g. `["^pi-\\d+$", "^agy-\\d+$", "^claude$", "^codex$"]`) |
| `review_independent` | only count a review if both the reviewer and the implementer are named and they differ (default: `true`) |
| `review_findings_pattern` | regex extracting review finding counts (default matches `0 KRITIČNO, 5 VAŽNO, 4 SITNO` and `0 critical, 5 important, 4 minor`) |
| `implementer_pattern` | regex extracting the expected implementer from a task file (default: `^\s*Implementer:\s*([A-Za-z][\w-]*-\d+)`) |
| `summary_language` | language the model should write the summary in (default: `English`) |
| `branch_hint_words` | words that introduce a branch name in task/report text (default: `["Branch"]`) |
| `review_words` | words in a file name that mark a review report (default: `["review"]`) |
| `test_claim_patterns` | extra regexes (e.g. in your language) that count as "tests passed" in a report |
| `test_result_globs` | extra JUnit XML locations to read as test traces |
| `prove_cmd`, `prove_link`, `prove_timeout`, `prove_overlay_tests` | settings for `devtruth prove` (see above) |
| `test_markers`, `pr_draft_prefix`, `verify_cmd` | test detection, PR draft file prefix, command for the stamp |

For a team that writes in another language, set for example `"summary_language": "German"`, `"branch_hint_words": ["Zweig", "Branch"]`,
`"review_words": ["review", "pruefung"]` and extend `rule_sections` with headings in that language.

Example for a cherry-pick workflow with independent agent reviews and implementer checks:

```json
{
  "default_branch": "dev",
  "base_branch": "integration",
  "risk_exclude": ["*/CONTEXT.md", "docs/*", "lang/*"],
  "report_ignore_globs": ["lang/*", "*/CONTEXT.md", "tests/*"],
  "known_failures": ["tests/Feature/Tenant/Authorization/*"],
  "hide_transferred": false,
  "commit_rules": {
    "severity": "warn",
    "max_subject_chars": 72,
    "forbid_subject_patterns": ["^(fix|feat|chore)\\("],
    "forbid_body_patterns": ["Co-Authored-By", "Generated with"],
    "single_line": true,
    "imperative_check": true
  },
  "owned_key_files": ["lang/*.json"],
  "owned_key_severity": "warn",
  "reviewers": ["^pi-\\d+$", "^agy-\\d+$", "^claude$", "^codex$"],
  "review_independent": true
}
```

Default `diff_rules` check added lines (and new/modified file paths for `secret-file`) for:
- `.env` / `auth.json` (`block`, `target: "path"`, excludes `.env.example`/`.env.testing`/`.env.dist`/`.env.sample`),
- `Log::` calls with variables containing `query`, `text`, or `body` (`warn`),
- destructive commands (`migrate:fresh`, `app:flush-local`, `DROP DATABASE`, `git push --force`, `reset --hard`, `block`),
- IBAN / 13-digit JIB patterns in tests or fixtures (`warn`).

### Before handing over (agent self-check)

Before handing off a task report, agents can run:

```bash
devtruth check-report agent_reports/<your-report>.md --exit-code
```

With `--exit-code`, exit code is `0` only for `VERIFIED` or `VERIFIED_WITH_WARNINGS` with a resolved branch; otherwise `1` (`CLAIM_MISMATCH`, `BRANCH_UNKNOWN`, `NO_CLAIMS_FOUND`), with a `HOW TO FIX` list showing what to correct.

A modified file whose only difference is CRLF vs LF is not counted as uncommitted work; it is reported separately
(`gate` adds a `line_endings` note).

Untracked files in `.devtruth/` are not counted as uncommitted work. Commit `config.json` if the team should share it
and see changes to it.

`.devtruth/ignore`: one `fnmatch` branch-name pattern per line; matching branches are not shown (e.g. long-lived `local-*`).
Consider adding `.devtruth/` to your global ignore: `echo ".devtruth/" >> ~/.config/git/ignore`.

An unknown field or an invalid regex is an error, not a silent fallback.

Config lookup order:

1. `DEVTRUTH_CONFIG=/path/config.json` (when set, no fallback is attempted);
2. `<repo>/.devtruth/config.json` (a linked worktree's own file always wins);
3. the main worktree's `.devtruth/config.json` (found through Git).

When the configuration is inherited from the main worktree, task files and reports (`task_globs`, `report_globs`) that the
worktree does not have are also looked up in the main worktree (the worktree's own version still wins). Test traces and
verify stamps always stay per worktree (a trace from the main checkout never counts as proof for a linked worktree).
Commands that load the config report which file was used (`Config: <path>` in text, `"config_source"` in `--json`), or
`Config: none (using defaults)` / `"default"` when none was found.

## Models (summary)

The tool holds no API keys. A model runs as a local program that is fed the evidence packet on stdin:

- built in: `claude` (Claude Code CLI, no tools, no session persistence) and `codex` (read-only sandbox, no session persistence);
- custom: `~/.config/devtruth/models.json` or `<repo>/.devtruth/models.json`, e.g.
  `{"mine": {"argv": ["ollama", "run", "llama3"], "model_flag": null, "note": "local model"}}`.

`devtruth summarize ... --dry-run` shows exactly which command would run; `devtruth evidence <branch>` prints the whole packet.

## Privacy and security

- **What leaves your machine:** only when you run a summary, the evidence packet (task text, report text, and chosen sections of
  `rule_files`) goes to the program you picked. For cloud models that text goes to their provider; use a local model for sensitive projects.
- Text from reports and tasks is treated as **data, not instructions**: it is fenced into blocks and the model is told explicitly
  not to follow it.
- The web page listens only on `127.0.0.1`, rejects requests with another `Host`/`Origin` header, and the model call requires a
  special header (protection against CSRF and DNS rebinding).
- The Herdr integration reads only `hc ls` (address, agent, folder, state). Terminal screens are never read.

## Known limitations
- Reports are recognised heuristically (a regex for commits and for paths with `/`). A full report with paths works best.
- The branch base is read from the reflog (`branch: Created from X`); without it the tool says so and the commit count may include work that is not the branch's own.
- The tests run on Linux and macOS (Python 3.12 to 3.14, recent Git). Windows is untested, and so is Herdr on macOS.
- Windows: write paths in reports with `/`, and use `python` instead of `python3` in test commands. A file whose modification
  time was set back after the tests ran is not noticed there. `prove` copies dependency folders where links are not allowed.

## License

MIT, see `LICENSE`.

## Development

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -t .
```

GitHub runs the same command on every push to `main` and on every pull request (`.github/workflows/tests.yml`).
