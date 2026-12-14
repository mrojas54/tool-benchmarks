---
name: cache-token-metrics
description: Measure a lattice-orchestrator run's cache-token cost (read + creation, per run, normalized per ticket) from its raw Claude transcripts — steps 1-4 of the token benchmark. Use when benchmarking orchestration token footprint, comparing a run before/after a change, or validating the lattice token-reduction levers. Engine is `toolbench.passive --run-manifest` (S40): run-grain grouping is a dimension ON the passive analyzer, not a standalone reader.
---

# cache-token-metrics

**Did a change cut a run's token cost?** Compare cache reads and creation
per ticket. A session can span several branches, so the analyzer counts
only the entries that match the run.

Session summing goes through **`ClaudeParser`** (S39 / CQ 1.2) — the same parse path as
every other passive-analyzer report. Run-grain grouping (`--run-manifest` / `--tickets`)
is TB-27 / S40: it landed as a grouping dimension on `toolbench.passive` itself, so there
is one analyzer and one number — no separate run-aggregation CLI to drift against it.

**Runs against `~/.claude/projects`** — invoke from `~` (cwd hygiene), not from a project
checkout, so the read doesn't bill an unrelated project's cache. Transcripts elsewhere
(Claude desktop's `~/Library/Application Support/Claude/local-agent-mode-sessions/<…>/.claude/projects/`,
or an archive copied from another machine) take `--index-source raw --raw-root PATH`;
check the Summary's `Raw root scanned:` line to confirm which tree the numbers came from.

## The measurement (recipe steps 1-4)

1. **Pick two comparable runs.** Best: replay one small throwaway contract, levers off vs
   on. Cheapest: one recent pre-change run vs one new post-change run of *similar ticket
   count*. Record each run's `.lattice/orchestration/agents.md`, its Lattice ticket count,
   and its time window from `run-state.md`.
2. **Build the run manifest.** JSON, written by the orchestrator **at dispatch** (agents.md
   discards its Branch column once the run finishes, so reconstructing it after the fact
   isn't reliable): `{"run": "2", "tickets": ["TB-18", "TB-19"], "branches":
   ["feat/tb-18", "tb-19-pytest-gate"], "worktrees": ["~/wt/tb-19"]}`. `branches` is
   required — an empty or missing list is refused as malformed rather than silently
   attributing nothing. `worktrees` is optional but **list every delegator worktree**:
   delegators that run on a detached HEAD stamp `gitBranch="HEAD"`, and their worktree
   path is then the only thing that can tie their usage to the run (paths must be
   absolute or `~`-relative; never list the repo root). No run-id exists inside a
   transcript — the branch and worktree sets in this manifest *are* the correlation.
3. **Check which entries count.** Put only named branches in `branches`.
   A named branch decides whether an entry counts even inside a listed
   worktree. For `gitBranch="HEAD"`, the entry's `cwd` must be at or below
   a listed worktree. Nested paths count once under the deepest match.
4. **Compare per ticket.** `--run-manifest` sums both kinds of match.
   `--tickets N` overrides the manifest ticket count. Without either count,
   the report omits the per-ticket line. The CLI rejects `--tickets 0`
   and ignores `--tickets` without `--run-manifest`.

```bash
# from ~ , per run. `toolbench` is installed editable into the repo's venv (src
# layout), so `uv run --project` resolves it from any cwd -- no PYTHONPATH, and
# no `cd`ing into the repo, which would defeat the cwd hygiene above.
# Discovery flags (--agent/--project/--since/--limit) still bound which sessions get
# scanned. The manifest selects matching entries within that scan.
uv run --project ~/tool-benchmarks toolbench passive \
    --agent claude --run-manifest run-A.json --tickets 12
```

## Reading the result — the traps

- **Win** = `TOTAL_BILLED`/ticket ↓ **with** `cache_read`/ticket ↓ **and** `cache_creation`
  flat-or-down.
- **Fake win** = `cache_read` ↓ but `cache_creation` ↑ by ~the same amount. A prefix-sharing
  change (per-ticket context extracts vs a shared contract) just moved cost between the two
  buckets; `TOTAL_BILLED` is unchanged. **This is why the reader always prints creation next
  to read** — cache-read alone misleads (S39). The eval
  `test_prefix_sharing_trap_read_drop_offset_by_creation_rise` pins exactly this.
- **`via worktree cwd`** shows the detached share already in the run total.
  Adding it again would double-count those tokens.
- **`detached-HEAD (unattributable)`** covers unclaimed detached usage
  anywhere in the scan, including input and output on uncached turns.
  Check the paths recorded at dispatch before treating it as missing run
  cost. A worktree with no detached matches may have used a named branch.
- **`unattributed`** covers other non-detached usage only in sessions with
  a matching branch or detached entry. See the [worked example](../../../README.md#run-cache-tokens).
- **Guardrails to check alongside tokens:** wall-clock (`run-state.md` timestamps),
  full-contract-escalation count (delegator completion comments — the Standard Clause 13
  flag), Result Validator pass rate. A token win that raises escalations or fails validation
  is not a win.
- **Caveats to state in any writeup:** observational (uncontrolled) comparisons are confounded
  by run difficulty — normalize per ticket and say so; n=1-vs-1 is directional, not
  significant. The `/session-report` skill cross-checks these numbers from the same data via
  an independent implementation.

## Evals

Fixture-backed pytest, under the repo's standard gate — no dedicated test file for this
skill; the contracts live where the code that implements them lives:

```bash
cd ~/tool-benchmarks && uv run pytest -q tests/test_parsers.py tests/test_reducer.py tests/test_run_manifest.py tests/test_report.py
```

- **`tests/test_parsers.py`** — per-session read+creation summation, `0`-not-`None` when
  usage is present with zero cache, `None` when unmeasured, and `gitBranch` bucketing
  (including the no-`gitBranch`-on-the-entry case, which buckets under `""`).
- **`tests/test_reducer.py`** covers mixed sessions, matching and unmatched
  worktrees, missing branches, per-ticket normalization and prefix sharing.
- **`tests/test_report.py`** checks that the Summary distinguishes the
  included worktree subtotal from unclaimed detached usage.
- **`tests/test_run_manifest.py`** — the run-manifest JSON reader itself (malformed/empty
  `branches`, non-JSON input, UTF-8 errors).

## Engine & scope

`ClaudeParser` in `src/toolbench/parsers.py` records session totals and
groups usage by branch. It also splits detached usage by directory.
`passive.py` passes each result to `Reducer`, which uses the manifest in
`run_manifest.py` to select matching entries. `report.py` renders the
run totals and per-ticket figures.
