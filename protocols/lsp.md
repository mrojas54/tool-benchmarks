# LSP token run sheet — gopls LSP vs `rg` on mirrorball (S44)

This measures what one tool saves on a whole task, not on one call. You run the
same prompt in fresh Claude Code sessions, some with the tool and some without,
then score the transcripts with `toolbench lsp`. The first use is the gopls-lsp
plugin (Claude Code's `LSP` tool) on mirrorball's Go code; the task below is the
one from the "Test the gopls LSP plugin on mirrorball" session (2026-12-12),
which confirmed every LSP answer against `rg`. That session showed the answers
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

`toolbench lsp` refuses the comparison if a "with" session never called `LSP` (the
plugin did not load) or a "without" session did (the tool was not disabled).

## The prompt (paste exactly, both arms)

```text
Read-only task on mirrorball's Go code. Make no edits, commits, or config
changes, and create no go.work. If the LSP tool is available, load it with
ToolSearch select:LSP and use it; otherwise use rg and Read.

Answer each question:
1. goToDefinition of analytics.Open at cmd/mb/main.go:70 (cursor on Open).
   Expected: backend/analytics/store.go:117, not the import line.
2. findReferences of Open at backend/analytics/store.go:117:6. List every caller.
3. incomingCalls of collect at backend/analytics/query.go:271:6. List the
   calling functions and call sites.
4. goToImplementation of querier at query.go:267:6.
5. hover on Open at cmd/mb/main.go:70: give the signature.
6. documentSymbol of backend/analytics/store.go: list the top-level declarations.
7. outgoingCalls of collect: list what it calls.
8. workspaceSymbol for "collect": where is it defined?

Done means a short table: operation, answer. Keep the reply under 200 words.
```

Reference answers from the 2026-12-12 session, for checking that both arms got
the task right (a cheap wrong answer is not a saving): 6 external callers of
`analytics.Open` plus 2 in-package test calls; 9 functions and 14 call sites for
`collect`; `querier` implemented by `sql.DB`, `Conn`, `Tx`; signature
`func analytics.Open(path string) (*analytics.Store, error)`; 15 top-level
declarations in `store.go`; `collect` calls `QueryContext`, `Next`, `Err`,
`Close`; `collect` defined at `query.go:271`.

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
reference above) and both arms ran on one model (the report names a mismatch).
