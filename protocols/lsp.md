# LSP token run sheet — gopls LSP vs `rg` on mirrorball (S44)

This measures what one tool saves on a whole task, not on one call. You run the
same prompt in fresh Claude Code sessions, some with the tool and some without,
then score the transcripts with `toolbench lsp`. The first use is the gopls-lsp
plugin (Claude Code's `LSP` tool) on mirrorball's Go code; the task below uses
the same eight LSP operations as the "Test the gopls LSP plugin on mirrorball"
session (2026-12-12), which confirmed every LSP answer against `rg`. That session showed the answers
are right. This run asks what they cost.

The context panel in the desktop app (Messages, MCP tools, and so on) is a
snapshot of the window, not of what the task spent. Do not use it as the
measurement. `toolbench lsp` reads every billed API response in the transcript.

## Setup (both arms)

- Start each session **from the mirrorball repo root** (`cd ~/mirrorball &&
  claude`), so gopls loads the right module. A session rooted elsewhere gets the
  "not included in your workspace" warning and the LSP arm measures a broken tool.
- Same commit, same model, same effort for every session. Note the commit:
  `git -C ~/mirrorball rev-parse --short HEAD`.
- One fresh session per run. Do not resume, fork or compact. Do not chat in the
  session beyond pasting the prompt.
- Run at least **3 sessions per arm**. With fewer, the report says the delta
  shows a direction, not a confirmed saving, because run-to-run variance is
  unmeasured. Alternate the arms (with, without, with, ...) so a cache warmed by
  one arm is not always helping the same arm.

## The two arms

| arm | how to start it |
|---|---|
| with | `claude` with the gopls-lsp plugin enabled. Turn 1 of the prompt loads `LSP` via ToolSearch. |
| without | `claude --disallowedTools LSP`. The prompt is the same; the model answers with `rg` and `Read`. |

`toolbench lsp` checks every session on its own and refuses the comparison if any
"with" session never called `LSP` (the plugin did not load) or any "without"
session did (the tool was not disabled), naming the transcript to repeat. It also
refuses a transcript passed twice (one run counted as several).

## The prompt (paste exactly, both arms)

Each question names a different symbol, and no question gives away another's
answer, so every lookup has to be done. The answers are in the scoring guide
below, not in the prompt. Do not paste the guide into the session.

```text
Read-only task on mirrorball's Go code. Make no edits, commits, or config
changes, and create no go.work. If the LSP tool is available, load it with
ToolSearch select:LSP and use it; otherwise use rg and Read.

Answer each question:
1. cmd/mb/main.go calls analytics.Open. Give the file and line where Open is
   defined.
2. List every use of the type analytics.Filter outside backend/analytics
   (file:line).
3. Which functions call estimateClaude? Give each caller and its call site.
4. Which types satisfy the unexported querier interface in package analytics?
5. What is the exact signature of display.Plain?
6. List the top-level declarations in backend/analytics/review_progress.go.
7. Which functions does ResolveLogRoot call?
8. In which file and on which line is the function collectLiveRows declared?

Done means a short table: question, answer. Keep the reply under 200 words.
```

| # | LSP operation it exercises |
|---|---|
| 1 | goToDefinition |
| 2 | findReferences |
| 3 | incomingCalls |
| 4 | goToImplementation |
| 5 | hover |
| 6 | documentSymbol |
| 7 | outgoingCalls |
| 8 | workspaceSymbol |

## Scoring guide (keep out of the session)

A cheap wrong answer is not a saving, so check each run's table against these
before scoring it. Computed with `rg` and `Read` at mirrorball `0589c89`; if
your commit differs, re-check the answers that changed.

1. `backend/analytics/store.go:117`, not the import line.
2. 8 uses: `tui/review_test.go:33`; `tui/tui.go:78`, `:134`, `:190`, `:249`;
   `cmd/mbquery/main.go:208`, `:210`, `:213`.
3. 2 callers: `readDashboard` (`backend/analytics/query.go:116`) and
   `(Turn).Estimate` (`backend/analytics/pricing.go:118`).
4. `*sql.DB`, `*sql.Conn`, `*sql.Tx`.
5. `func Plain(s string) string`.
6. 11: types `ReviewProgressStore`, `ReviewProgress`, `ReviewCheckResult`;
   const `reviewProgressSchema`; funcs `OpenReviewProgress`,
   `initializeReviewProgress`; methods `(*ReviewProgressStore).Close`, `.Read`,
   `.SavePrediction`, `.SaveCheck` and `(CaseReview).ProgressKey`. Methods
   listed under their type count the same.
7. `filepath.Abs`, `filepath.EvalSymlinks`, `os.Stat`, `FileInfo.IsDir`,
   `fmt.Errorf`.
8. `backend/analytics/live.go:184`.

Mark a run wrong if any answer is wrong, and repeat it rather than score it.

## Find the transcripts

Claude Code writes each session to
`~/.claude/projects/-Users-<you>-mirrorball/<session-uuid>.jsonl`. List the
newest ones with:

```sh
ls -t ~/.claude/projects/-Users-$(whoami)-mirrorball/*.jsonl | head
```

Subagent transcripts beside a session (`<session-uuid>/subagents/*.jsonl`) are
folded in automatically; pass `--exclude-subagents` to leave them out.

## Score

```sh
uv run --project ~/tool-benchmarks toolbench lsp \
  --with    <with-1>.jsonl    --with    <with-2>.jsonl    --with    <with-3>.jsonl \
  --without <without-1>.jsonl --without <without-2>.jsonl --without <without-3>.jsonl \
  --out reports/gopls-mirrorball-lsp.md
```

`--tool` defaults to `LSP`. For another tool, name it exactly as the transcript
records it (for an MCP server, `mcp__<server>__<tool>`), repeating `--tool` for
each name that counts.

## Reading the report

Each row is a per-session mean; delta is with minus without, so negative means
the tool spent less. **Total tokens** is the headline. Cache read is usually most
of it, and is cheaper per token than creation, so read the cache creation row
too before calling a saving. The tool-result payload row (`chars / 4`) is the
context the tool's answers put into the window, the same metric the probes use.
A saving counts only when the answers were also right (check them against the
scoring guide) and both arms ran on one model (the report names a mismatch).
