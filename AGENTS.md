# AGENTS.md

`toolbench` is an offline, stdlib-by-default Python CLI harness. There is no
server or database. Use the `passive`, `probe`, and `worktrees` CLIs; treat the
hermetic test suite plus strict gate as end-to-end coverage. README and
`pyproject.toml` are the source of truth for routine commands.

## Toolchain and gate

- The project is `uv`-managed and requires Python >=3.13. Run tools from this
  repository root via `uv run`; use `uv sync` when explicit provisioning is
  needed. Runtime deps stay empty (stdlib-only by default); the optional
  `tracing` extra adds Laminar (`lmnr`) without changing the default install.
  Console tracing also requires `TOOLBENCH_TRACING=1` (#104) and a present
  `LMNR_PROJECT_API_KEY` (named in `.env.example`; see README "Optional Laminar
  tracing"). The `dev` group holds only the gate tools (`ruff` / `mypy` /
  `pytest`); `#104` removed `logfire` from `dev`.
- Before a PR, run `uv run ruff check .`,
  `uv run python -m toolbench.complexity_gate --base origin/main`,
  `uv run mypy --strict src/toolbench tests`, and `uv run pytest -q`. Optional
  complexity_gate flags: `--root` (default cwd), `--threshold`,
  `--warning-delta`, `--ruff` (Ruff executable). The base-relative gate fails
  only on regressions; the hermetic suite pins the absolute over-threshold set
  empty (`test_no_first_party_function_exceeds_the_threshold`, #132). Do not
  substitute `unittest discover`: it misses module-level pytest tests and
  executes module-level report code. A bare `uv run mypy` also mirrors that
  scope via `[tool.mypy]` in `pyproject.toml` (does not descend into `tools/`).
  Ruff's `[tool.ruff.lint] select` is pinned explicitly (#120) — do not rely on
  Ruff's expanding defaults; widen the list only after triaging findings on
  this tree (comments in `pyproject.toml` record what was adopted vs skipped).
- Optional live dependencies (`agentsview`, Claude/Codex archives, Hermes) are
  not required for the gate; skips for absent live archives are expected. On the
  default install the hermetic suite is ~764 passing / 4 skipped; with
  `uv sync --extra tracing` it is ~765 / 3 (the observability skip becomes a
  pass). The four default skips: optional-tracing (`lmnr` missing), corpus
  fixtures (`TOOLBENCH_CORPUS_TESTS`), Hermes live-archive (`TOOLBENCH_LIVE`),
  and the sidecar-less WAL classic-reject pin in `test_hermes.py` when this
  SQLite build no longer rejects that shape (build-dependent, not a missing
  lane).
- Each coverage-oriented skip runs somewhere, and the "somewhere" is recorded so
  a skip is never mistaken for coverage: the optional-tracing test runs in the
  `tracing` job of `ci.yml` (shallow checkout; no complexity base); the corpus
  fixtures run in `.github/workflows/corpus.yml` (weekly, on demand, and on
  corpus-touching PRs); the Hermes live-archive test is deliberately
  operator-run before a release, per EVALUATION.md. Adding another
  environment-gated skip that needs a lane means naming that lane too.
  The corpus path filter covers `corpus/**`, `src/toolbench/corpus/**`,
  `complex.py`, `complex_runner.py`, the fixture test, and the workflow
  itself — **not** `shell_safety.py` or `tests/test_shell_safety.py` (audit-only
  edits stay on the hermetic gate). Local corpus acceptance (after
  `corpus/vendor.sh`):
  `TOOLBENCH_CORPUS_TESTS=1 uv run pytest -q tests/test_complex_fixtures.py`.
## Repository integrity

- Install the clone-local Lattice guard once with
  `ln -sf ../../.githooks/pre-commit .git/hooks/pre-commit`. Never set
  `core.hooksPath` because existing post-commit/post-rewrite hooks must remain.
- Create tasks only with `lattice create`; never write `.lattice/tasks/*.json`
  directly. Snapshots without a `task_created`-headed event log cannot be
  rebuilt reliably.
- `uv run toolbench worktrees` reports every linked worktree with a verdict and
  its idle age (precedence `LOCKED > DIRTY > UNIQUE-WORK > CLAIMED > SAFE`).
  `--reclaimable-only` narrows it to `SAFE` trees that are idle ≥`IDLE_DAYS`
  (7); a live upstream is a standing `CLAIMED` exemption that never expires.
  `--hook` is a mutually exclusive SessionStart mode (registered in tracked
  `.claude/settings.json`): speaks only for `source` ∈ `{startup, resume}`
  (silent on `compact`/`clear`/`fork`), silent unless something is reclaimable,
  always exit 0, never deletes. Reclaim with the procedure below.
- Reclaim a stale worktree with `git worktree remove <path>` **then**
  `git branch -d <branch>` — the order is required, since git refuses to delete
  a branch a linked worktree holds checked out. Select candidates with
  `uv run toolbench worktrees --reclaimable-only` (full table:
  `uv run toolbench worktrees`). Do not select by grepping
  `%(upstream:track)` emptiness — empty means both "in sync" and "no upstream".
  Do not rely on `commit-commands:clean_gone`: it greps `git branch -v` for the
  literal `[gone]`, but real output is `[origin/<name>: gone]`, so it matches
  nothing here and reports success having removed nothing. Nested agent
  worktrees land under gitignored `.claude/worktrees/` (tracked in
  `.gitignore`, not only `.git/info/exclude`).
- Reports are generated under gitignored `reports/`. Parallel-run artifacts
  under `.bmad-loop/` and `.humanlayer/tasks/` (plus
  `.humanlayer/workspace.local.json`) are also gitignored;
  `.humanlayer/workspace.json` stays committable.

## Analyzer and probe constraints

- Raw passive scans default to `~/.claude/projects`; the first path segment is
  the project. Subagents live at
  `<project>/<session-uuid>/subagents/*.jsonl`, retain the owning project, and
  can be dropped with `--exclude-subagents`.
- `toolbench.probe` requires `--session <probe.jsonl>` before writing a report;
  use `--allow-seeded` only for a baseline-only table. Fixtures are valid smoke
  inputs. Hermes `--format trace` is not turn-isolable; use native Claude
  transcripts for probes.
- `toolbench lsp` (S44) compares whole sessions with vs without a tool; it
  refuses a "with" arm that never called the tool and a "without" arm that
  did. Run sheet: `protocols/lsp.md`.
- `--run-manifest <run.json>` belongs to `toolbench.passive`. Outside the
  checkout, invoke the installed console script with
  `uv run --project ~/tool-benchmarks toolbench passive --run-manifest run.json`.
  List named branches in `branches`. A detached `HEAD` entry counts when its
  `cwd` is at or below a listed worktree. The run total already includes
  `via worktree cwd`. Unmatched detached usage appears separately.
- `--limit` is a global recency cap, so per-agent sample fractions may differ or
  vanish. Treat cross-agent ratios as comparable only when no uneven-sampling
  warning is emitted. Attribution must use observed truncation/skip signals;
  flag negative remainders as drift.
- The discovery-only "no sessions matched" early return gates on
  `sessions_scanned == 0`, not `calls_joined == 0`: a `--date-from`/`--date-to`
  window that still scans sessions (but joins zero calls) renders the report
  and honors `--out` (#135 / S35). TB-34 census disclosure still applies when
  discovery reaches nothing.
- Every `agentsview` subprocess is bounded by `AGENTSVIEW_TIMEOUT_S` (60s);
  override with `--agentsview-timeout SECONDS` (`0` = unbounded). A mid-scan
  hang skips that session as `export_timeout` (`AgentsViewTimeout` →
  `EXPORT_TIMEOUT`); under `--index-source auto`, a hang at the probe or
  mid-listing falls back to raw. The Summary names the ceiling only when it
  truncated the corpus or the run was unbounded (TB-39) — see README
  `--agentsview-timeout`.
- Freeze replay (manifest v2, TB-37) restores the freeze-time census as a
  **historical** denominator only when `census_includes_subagents` is present
  and matches the replay's `--exclude-subagents` choice. A v1 manifest, a v2
  write without a census, a legacy v2 census missing that key, or a mismatched
  subagent filter each leave fractions unavailable and name the reason.
  Unreadable / malformed / non-UTF-8 freeze paths, a directory at the path, or
  a write failure are hard stops (`fatal freeze error`, exit 1) — not
  tracebacks (S23 / PR #87). A first write is **refused** when nothing would be
  scanned, so write-once can never pin a set that replays to zero: discovery
  matching zero sessions, or a selection matching only subagent sessions under
  `--exclude-subagents`. The guard measures the post-filter scan set *before*
  writing (#132); both cases exit 1 and create no file. The message names which
  case applies, since one is fixed by widening filters and the other by dropping
  the flag. The read side mirrors it: a manifest already on disk that pins
  zero refs (pre-guard, hand-edited, or truncated) is refused on replay --
  `fatal freeze error`, exit 1, file left as found -- while a pin whose refs
  have all vanished since still replays and names the vanished count.
- `ensure_deps` / `provision_worktree` default to the **packaged** manifest
  (`src/toolbench/corpus/manifest.json`); custom corpora must pass their own
  manifest explicitly so a stale generated `corpus/manifest.json` cannot change
  a trial SHA. `ensure_deps` also pins npm manifest copies and warmup cwd to
  that entry's SHA via `git show` / `git archive` — never corpus `HEAD` (#99).
  After a successful build it stamps `.manifest-sha`; on the next call a
  missing or drifted stamp wipes cached dep trees and rebuilds (#102).
- `complex_runner._assert_deps_base_safe` rejects a replaceable deps-cache leaf
  (including a dangling symlink) *before* `resolve()`, then requires FS-root
  divergence from the corpus, sticky-safe ancestors, and a private uid-owned
  directory under `gettempdir()/vendor-cache-<uid>`.

## Module ownership

Aggregation is in `reducer.py`; markdown/fingerprints in `report.py`
(per-section `_render_*` helpers plus sampling apportionment); freeze I/O in
`freeze.py`; run-manifest I/O in `run_manifest.py`. `passive.py` owns CLI
orchestration: `main()` runs named phases `_plan_freeze` → `_resolve_corpus`
(replay-vs-discover) → `_scan_refs` → render/write, plus compatibility
re-exports; the freeze-replay guards (AgentsView `is_subagent` restamp and the
empty-replay refusals) live in `replay.py`. `sources.py` owns multi-agent discovery, AgentsView/raw loaders, and
`AgentCensus`; `hermes.py` owns the read-only SQLite session read (discovery
still comes from AgentsView). `registry.py` holds the ordered adapter list and
`pick_adapter` (breaks the `hermes.py` ↔ `adapters.py` cycle); `adapters.py`
owns `detect_parser` / schema errors / `ComposedAdapter`.
`parsers.py` owns one class per schema (`ClaudeParser` / `CodexParser` / …);
`probe.py` owns the active tool-vs-Bash comparison CLI (`--session` /
`--allow-seeded`). `transcript.JsonLines` is the shared JSONL reader for
**parsers** (blanks skipped; undecodable / non-object lines counted) — not for
`adapters.detect_parser`, which sniffs raw lines over `DETECT_WINDOW` so the
head can be replayed and a garbage blob cannot unbound the read (#132). The
complex debug probe is `complex.py` (defects, scoring, profile render) plus
`shell_safety.py` (arm / read-scope audits; lexical containment; Glob
`path`+`pattern`; re-exported from `complex`) plus `complex_runner.py`
(worktree, deps cache, trial driver) — library only, no CLI yet. Harbor packaging for selected
complex probes lives under `benchmarks/harbor/toolbench-complex/` (not a
console subcommand).
`worktrees.py` owns the linked-worktree inventory CLI (`classify` /
`reclaimable` / `--hook`); it prints only and never removes a tree or ref.
`complexity_gate.py` owns the cyclomatic-complexity regression check
(`compare_complexity` / `evaluate_repository`); invoke via
`python -m toolbench.complexity_gate`, not the console script.
Opt-in Laminar observability lives in `observability/setup_tracing.py`
(`setup_tracing` / `load_laminar`) and `tracing.py` (`run_traced`); `cli.py`
wraps real console processes only when `argv is None` and
`TOOLBENCH_TRACING=1`, and skips tracing for `worktrees --hook`.
