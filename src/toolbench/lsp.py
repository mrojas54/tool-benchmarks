"""Session A/B token comparison: the same task run with and without one tool (S44).

The probe (`toolbench.probe`) prices a single call. This prices a whole task: the
operator runs one prompt in two fresh Claude Code sessions -- one where the tool
under test is available (the "with" arm) and one where it is not (the "without"
arm) -- and the totals are diffed from the transcripts. The first user is the
gopls LSP plugin on mirrorball: does `LSP` for cross-package Go lookups spend
fewer tokens than `rg` for the same answers? See `protocols/lsp.md`.

Every number comes from the transcripts' own `usage` records, charged once per
API response (S43), plus the joined tool-result payload (`chars / 4`, the
repo's context-cost metric). Nothing is seeded and nothing is estimated.

The comparison is refused, never softened, when it would measure the wrong
thing: any "with" session that never called the tool, any "without" session
that did (each checked on its own, after its subagents are folded in, so one
good run cannot carry a bad one), an empty arm, a transcript passed twice, an
`--out` that is one of the inputs, or a session file with no `usage` at all.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from toolbench.adapters import UnknownSchema, detect_parser
from toolbench.parsers import ClaudeParser
from toolbench.probe import BASH_TOOL_NAME

DEFAULT_TOOL = "LSP"
DEFAULT_OUT = Path("reports/lsp-comparison.md")
# Below this many sessions per arm, a delta is one run against one run: it can
# show a direction, not a confirmed saving (run-to-run variance is unmeasured).
MIN_SESSIONS_FOR_CLAIM = 3


class LspRefused(RuntimeError):
    """Raised when the two arms cannot be compared honestly (S44)."""


@dataclass
class ArmTotals:
    """Summed usage and tool counts for one arm, across its session files."""

    label: str
    sessions: int = 0
    subagent_files: int = 0
    responses: int = 0
    input_tokens: int = 0
    cache_creation_tokens: int = 0
    cache_read_tokens: int = 0
    output_tokens: int = 0
    tool_calls: int = 0
    focus_calls: int = 0
    bash_calls: int = 0
    result_tokens: int = 0
    # Billed responses per model, counted where usage is charged (S44).
    models: dict[str, int] = field(default_factory=dict)
    # One entry per session (its subagents folded in), for per-run validation.
    per_session: list[tuple[Path, int]] = field(default_factory=list)

    @property
    def total_tokens(self) -> int:
        return (
            self.input_tokens
            + self.cache_creation_tokens
            + self.cache_read_tokens
            + self.output_tokens
        )


def subagent_files_for(session: Path) -> list[Path]:
    """Subagent transcripts Claude Code writes beside a session (`<uuid>/subagents/`).

    A subagent's tokens are part of the task's cost. Leaving them out would
    understate whichever arm delegated more, so they are folded in by default.
    """
    directory = session.with_suffix("") / "subagents"
    if not directory.is_dir():
        return []
    return sorted(directory.glob("*.jsonl"))


def _add_file(arm: ArmTotals, path: Path, tool_names: frozenset[str]) -> None:
    if not path.is_file():
        raise LspRefused(f"{path}: no such session file.")
    with path.open(encoding="utf-8") as handle:
        try:
            parser, replayed = detect_parser(handle)
        except UnknownSchema as exc:
            raise LspRefused(f"{path}: {exc}") from exc
        if parser.schema_tag != ClaudeParser.schema_tag:
            raise LspRefused(
                f"{path}: not a native Claude Code transcript "
                f"(detected {parser.schema_tag!r}); the A/B reads per-response usage, "
                "which only Claude transcripts carry."
            )
        result = ClaudeParser().parse(
            replayed, agent="claude-code", source="raw", project=path.parent.name
        )
    if result.session_cache_read_tokens is None:
        raise LspRefused(
            f"{path}: no message carries usage, so this session is unmeasured. "
            "An unmeasured session would count as zero tokens and fake a saving."
        )
    arm.responses += result.session_usage_messages
    arm.input_tokens += result.session_input_tokens
    arm.cache_creation_tokens += result.session_cache_creation_tokens or 0
    arm.cache_read_tokens += result.session_cache_read_tokens
    arm.output_tokens += result.session_output_tokens
    for model, count in result.usage_by_model.items():
        arm.models[model] = arm.models.get(model, 0) + count
    for call in result.calls:
        arm.tool_calls += 1
        arm.result_tokens += call.tokens
        # Two independent tests: with `--tool Bash` a call is both.
        if call.name in tool_names:
            arm.focus_calls += 1
        if call.name == BASH_TOOL_NAME:
            arm.bash_calls += 1


def measure_arm(
    label: str,
    sessions: Sequence[Path],
    tool_names: frozenset[str],
    *,
    include_subagents: bool = True,
) -> ArmTotals:
    """Sum one arm. Each path is one session; its subagents are folded in."""
    arm = ArmTotals(label=label)
    for session in sessions:
        arm.sessions += 1
        before = arm.focus_calls
        _add_file(arm, session, tool_names)
        if include_subagents:
            for sub in subagent_files_for(session):
                arm.subagent_files += 1
                _add_file(arm, sub, tool_names)
        arm.per_session.append((session, arm.focus_calls - before))
    return arm


def _identity(path: Path) -> tuple[int, int] | None:
    """(device, inode): the same file under any alias, symlink or hard link."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def input_files(sessions: Sequence[Path], *, include_subagents: bool) -> list[Path]:
    """Every transcript a run of `measure_arm` would read, subagents included."""
    files: list[Path] = []
    for session in sessions:
        files.append(session)
        if include_subagents:
            files.extend(subagent_files_for(session))
    return files


def check_inputs(files: Sequence[Path], out: Path | None) -> None:
    """Refuse a transcript read twice, and an `--out` that would overwrite an input.

    Passing one run three times would report `n=3` from one run; repeating one
    of several skews the mean. Identity is by file, not by spelling, so a path
    alias or a symlink is caught too.
    """
    seen: dict[tuple[int, int], Path] = {}
    for path in files:
        key = _identity(path)
        if key is None:
            continue  # missing files are refused, by name, when read
        if key in seen:
            raise LspRefused(
                f"{path} is the same transcript as {seen[key]}. Each run must be "
                "counted once, in one arm."
            )
        seen[key] = path
    if out is None:
        return
    # `reports/../w.jsonl` has no identity while `reports/` is missing; its
    # lexically resolved form does. `main` checks again after `mkdir`.
    for candidate in (out, out.resolve()):
        out_key = _identity(candidate)
        if out_key is not None and out_key in seen:
            raise LspRefused(
                f"--out {out} is the input transcript {seen[out_key]}; writing the "
                "report there would destroy it."
            )


def check_arms(with_arm: ArmTotals, without_arm: ArmTotals, tool_label: str) -> None:
    """Refuse a comparison that would measure something other than the tool."""
    for arm in (with_arm, without_arm):
        if arm.sessions == 0:
            raise LspRefused(f"the {arm.label!r} arm has no sessions.")
    # Each session on its own: an arm total would let one good run carry a bad one.
    missed = [str(path) for path, calls in with_arm.per_session if calls == 0]
    if missed:
        raise LspRefused(
            f"'with' session(s) never called {tool_label}: {', '.join(missed)}. Such a "
            "run measures the task without the tool. Check that the plugin loaded, "
            "then repeat that run."
        )
    used = [f"{path} ({calls})" for path, calls in without_arm.per_session if calls > 0]
    if used:
        raise LspRefused(
            f"'without' session(s) called {tool_label}: {', '.join(used)}. Disable the "
            "tool for that arm (`--disallowedTools`) and repeat that run."
        )


def _mean(value: int, sessions: int) -> float:
    return value / sessions


def _fmt(value: float) -> str:
    return f"{value:,.0f}" if value == int(value) else f"{value:,.1f}"


def _delta_cells(with_value: float, without_value: float) -> tuple[str, str]:
    delta = with_value - without_value
    sign = "+" if delta > 0 else ""
    pct = "—" if without_value == 0 else f"{sign}{delta / without_value * 100:.1f}%"
    return f"{sign}{_fmt(delta)}", pct


def render_report(
    with_arm: ArmTotals, without_arm: ArmTotals, tool_names: Sequence[str]
) -> str:
    """Markdown table of per-session means, with-minus-without (S44)."""
    tool_label = ", ".join(f"`{name}`" for name in tool_names)
    rows: list[tuple[str, int, int]] = [
        ("total tokens (input + cache creation + cache read + output)",
         with_arm.total_tokens, without_arm.total_tokens),
        ("input tokens (uncached)", with_arm.input_tokens, without_arm.input_tokens),
        ("cache creation tokens", with_arm.cache_creation_tokens,
         without_arm.cache_creation_tokens),
        ("cache read tokens", with_arm.cache_read_tokens, without_arm.cache_read_tokens),
        ("output tokens", with_arm.output_tokens, without_arm.output_tokens),
        ("tool-result payload tokens (chars / 4)", with_arm.result_tokens,
         without_arm.result_tokens),
        ("API responses", with_arm.responses, without_arm.responses),
        ("tool calls", with_arm.tool_calls, without_arm.tool_calls),
        (f"{tool_label} calls", with_arm.focus_calls, without_arm.focus_calls),
        ("Bash calls", with_arm.bash_calls, without_arm.bash_calls),
    ]
    lines = [
        "# LSP token comparison (S44)",
        "",
        f"Tool under test: {tool_label}. Values are per-session means; "
        "delta is with minus without, so a negative delta means the tool used fewer.",
        "",
        f"| metric | with (n={with_arm.sessions}) | without (n={without_arm.sessions}) "
        "| delta | delta % |",
        "|---|---|---|---|---|",
    ]
    for name, with_value, without_value in rows:
        w = _mean(with_value, with_arm.sessions)
        wo = _mean(without_value, without_arm.sessions)
        delta, pct = _delta_cells(w, wo)
        lines.append(f"| {name} | {_fmt(w)} | {_fmt(wo)} | {delta} | {pct} |")
    lines.append("")
    lines.extend(_caveats(with_arm, without_arm))
    return "\n".join(lines)


def _caveats(with_arm: ArmTotals, without_arm: ArmTotals) -> list[str]:
    notes = [
        "Usage is charged once per API response (S43). Subagent transcripts "
        f"folded in: with {with_arm.subagent_files}, without {without_arm.subagent_files}.",
    ]
    if min(with_arm.sessions, without_arm.sessions) < MIN_SESSIONS_FOR_CLAIM:
        notes.append(
            f"Fewer than {MIN_SESSIONS_FOR_CLAIM} sessions in an arm: this delta is "
            "one run against another and shows a direction, not a confirmed saving."
        )
    mixed = len(with_arm.models) > 1 or len(without_arm.models) > 1
    if mixed or set(with_arm.models) != set(without_arm.models):
        notes.append(
            "Models differ across billed responses "
            f"(with: {_models_label(with_arm)}; without: {_models_label(without_arm)}), "
            "so part of the delta may be the model, not the tool."
        )
    return [f"- {note}" for note in notes]


def _models_label(arm: ArmTotals) -> str:
    """`model ×responses` pairs, most-billed first; '' (no model named) as unknown."""
    ranked = sorted(arm.models.items(), key=lambda item: (-item[1], item[0]))
    return ", ".join(f"{name or 'unknown'} ×{count}" for name, count in ranked) or "none"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="toolbench lsp",
        description="Compare token use for the same task run with and without a tool (S44).",
    )
    parser.add_argument(
        "--with", dest="with_sessions", type=Path, action="append", default=[],
        metavar="SESSION.jsonl", help="A session run with the tool available. Repeatable.",
    )
    parser.add_argument(
        "--without", dest="without_sessions", type=Path, action="append", default=[],
        metavar="SESSION.jsonl", help="A session run without the tool. Repeatable.",
    )
    parser.add_argument(
        "--tool", dest="tools", action="append", default=None, metavar="NAME",
        help=f"Tool name that defines the 'with' arm, matched exactly (default {DEFAULT_TOOL}). "
        "Repeatable.",
    )
    parser.add_argument(
        "--exclude-subagents", action="store_true",
        help="Do not fold in <session>/subagents/*.jsonl.",
    )
    parser.add_argument(
        "--out", type=Path, default=DEFAULT_OUT, help="Report output path (created if missing).",
    )
    args = parser.parse_args(argv)
    tools: list[str] = args.tools or [DEFAULT_TOOL]
    tool_names = frozenset(tools)
    tool_label = ", ".join(tools)
    include = not args.exclude_subagents
    files = input_files(args.with_sessions + args.without_sessions, include_subagents=include)
    try:
        check_inputs(files, args.out)
        with_arm = measure_arm("with", args.with_sessions, tool_names, include_subagents=include)
        without_arm = measure_arm(
            "without", args.without_sessions, tool_names, include_subagents=include
        )
        check_arms(with_arm, without_arm, tool_label)
    except LspRefused as exc:
        print(f"toolbench lsp: refused: {exc}", file=sys.stderr)
        return 1
    # Render before touching the filesystem so a refused report leaves no trace.
    report = render_report(with_arm, without_arm, tools)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    try:
        # Authoritative: only now does every component of `--out` exist to stat.
        check_inputs(files, args.out)
    except LspRefused as exc:
        print(f"toolbench lsp: refused: {exc}", file=sys.stderr)
        return 1
    args.out.write_text(report, encoding="utf-8")
    print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
