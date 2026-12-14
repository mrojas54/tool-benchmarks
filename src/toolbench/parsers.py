"""Schema parsers (TB-13). One class per transcript schema. Stdlib only.

A parser interprets already-acquired lines. It never opens a file, never shells
out, and never decides which schema it is looking at -- `adapters.detect_parser`
does that by asking each parser's `claims_line`.
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import ClassVar

from toolbench.transcript import (
    DETACHED_BRANCH,
    BranchUsage,
    JsonLines,
    ParseResult,
    ToolCall,
    TurnStats,
    UsageProvenance,
    result_len,
)

# `hermes sessions export --format trace` stamps this on every record. It is a
# positive producer declaration, not an inference from a missing field: verified
# on every trace record, and absent as a top-level `version` from all 4,061 real
# claude transcripts in the local archive.
HERMES_TRACE_VERSION = "hermes-agent"

# Inefficiency-tag policy (CQ 3.1). Lived on `Reducer` as name frozensets; next
# agent meant another `if`. Stamp at emit so absorb only counts tagged facts.
# `ToolSearch` is also the synthetic name CodexParser assigns to nameless
# `tool_search_call` records (S33). `spawn_agent` is codex's fan-out primitive;
# `wait_agent` awaits an already-spawned subagent and is not itself a fan-out.
DEFERRAL_TOOL_NAMES = frozenset({"ToolSearch"})
SUBAGENT_TOOL_NAMES = frozenset({"Agent", "Task", "spawn_agent"})

# Printed in every report Summary so a saved report names the rule that produced its
# token numbers. Reports from before S43 lack the line, which is how to tell them
# apart: they summed every entry and overcount (M1, 20261130 tech-debt report).
USAGE_ACCOUNTING_NOTE = (
    "Usage accounting: charged once per API response (S43; keyed by `requestId`, "
    "else `message.id`). A report without this line predates S43 (2026-10-13) and "
    "overcounts tokens; do not compare its token totals with this one."
)


class TurnKeyError(ValueError):
    """Raised when `track_turns=True` but a turn cannot be keyed to `requestId`."""


def _claude_turn_key(entry: dict[str, object]) -> str:
    """Billing-unit key for an assistant record (S26). Requires `requestId`."""
    request_id = entry.get("requestId")
    if not isinstance(request_id, str) or not request_id:
        raise TurnKeyError(
            "assistant turn lacks requestId; cannot key usage to the billing unit (S26)"
        )
    return f"req:{request_id}"


def _is_assistant_message(entry: dict[str, object], message: dict[str, object]) -> bool:
    """User records carry `text` blocks too (tool results); they are not model output."""
    return entry.get("type") != "user" and message.get("role") != "user"


def _emits_non_tool_output(block: dict[str, object]) -> bool:
    """True for a block that costs `output_tokens` without being the tool call."""
    kind = block.get("type")
    if kind == "text":
        text = block.get("text")
        return isinstance(text, str) and bool(text.strip())
    return kind in ("thinking", "redacted_thinking")


def _as_usage_int(value: object) -> int:
    """Coerce a usage field to int; bools and non-numerics read as 0."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    return 0


@dataclass
class _UsageTally:
    """Session-grain usage totals plus per-branch buckets (S39/S40), accumulated
    across one parse. Mutable so the per-record helper can fold into it -- the five
    bare int counters it replaces could not be updated in place from a helper."""

    cache_read: int = 0
    cache_creation: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    usage_messages: int = 0
    by_branch: dict[str, BranchUsage] = field(default_factory=dict)
    detached_by_cwd: dict[str, BranchUsage] = field(default_factory=dict)
    # S44: billed responses per `message.model` ("" when absent).
    by_model: dict[str, int] = field(default_factory=dict)
    # S43: billing keys already charged in this parse, so a response written as
    # several entries (S26) is charged once.
    charged: set[str] = field(default_factory=set)


def _billing_key(entry: dict[str, object], message: dict[str, object]) -> str | None:
    """The response an entry's `usage` belongs to (S43): `requestId` (the S26 billing
    unit), else `message.id`. `None` when neither is present -- the entry is then
    charged on its own, since inventing a key would be guessing (S30)."""
    for value in (entry.get("requestId"), message.get("id")):
        if isinstance(value, str) and value:
            return value
    return None


def _already_charged(tally: _UsageTally, entry: dict[str, object], message: dict[str, object]) -> bool:
    """True when this entry's response was charged earlier in the parse (S43); marks
    it charged otherwise. Key-less entries are never deduplicated."""
    key = _billing_key(entry, message)
    if key is None:
        return False
    if key in tally.charged:
        return True
    tally.charged.add(key)
    return False


def _usage_buckets(tally: _UsageTally, entry: dict[str, object]) -> list[BranchUsage]:
    """The buckets one entry's usage folds into: its branch bucket, plus -- for a
    detached entry -- its `cwd` bucket, so a run-manifest worktree can claim it. A
    named branch needs no cwd split; the branch already says whose work it is."""
    branch = entry.get("gitBranch")
    branch_key = branch if isinstance(branch, str) else ""
    buckets = [tally.by_branch.setdefault(branch_key, BranchUsage())]
    if branch_key == DETACHED_BRANCH:
        cwd = entry.get("cwd")
        buckets.append(
            tally.detached_by_cwd.setdefault(cwd if isinstance(cwd, str) else "", BranchUsage())
        )
    return buckets


def _account_usage(tally: _UsageTally, entry: dict[str, object], message: object) -> None:
    """Fold one record's `usage` into the session tally and its branch bucket (CQ 1.2).

    Summed over every response that carries `usage`, not only tool_use turns --
    assistant turns without tools still bill. A record with no dict `usage` is a no-op,
    and so is a later entry of a response already charged (S43): Claude Code repeats
    one response's `usage` on each of its content-block entries, first copy wins.
    """
    if not isinstance(message, dict):
        return
    usage = message.get("usage")
    if not isinstance(usage, dict):
        return
    if _already_charged(tally, entry, message):
        return
    tally.usage_messages += 1
    model = message.get("model")
    model_key = model if isinstance(model, str) else ""
    tally.by_model[model_key] = tally.by_model.get(model_key, 0) + 1
    entry_read = _as_usage_int(usage.get("cache_read_input_tokens"))
    entry_creation = _as_usage_int(usage.get("cache_creation_input_tokens"))
    entry_input = _as_usage_int(usage.get("input_tokens"))
    entry_output = _as_usage_int(usage.get("output_tokens"))
    tally.cache_read += entry_read
    tally.cache_creation += entry_creation
    tally.input_tokens += entry_input
    tally.output_tokens += entry_output
    # S40: same pass, no second interpreter (CQ 1.2). Bucket by the ENTRY's branch,
    # not the session's -- sessions straddle.
    for bucket in _usage_buckets(tally, entry):
        bucket.read += entry_read
        bucket.creation += entry_creation
        bucket.input += entry_input
        bucket.output += entry_output
        bucket.messages += 1


def _track_turn(
    turns: dict[str, TurnStats],
    entry: dict[str, object],
    message: object,
    content: object,
    *,
    track_turns: bool,
) -> str | None:
    """Attribute one assistant record to its billing turn (S26), updating `turns`.

    Returns the turn key so this record's pending tool calls can be tagged with it,
    or `None` when turns aren't tracked or the record is not assistant output. May
    raise `TurnKeyError` when an assistant record lacks `requestId`.
    """
    if not (
        track_turns
        and isinstance(message, dict)
        and isinstance(content, list)
        and _is_assistant_message(entry, message)
    ):
        return None
    turn_key = _claude_turn_key(entry)
    stats = turns.setdefault(turn_key, TurnStats())
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "tool_use":
            stats.tool_uses += 1
        else:
            stats.non_tool_output |= _emits_non_tool_output(block)
    return turn_key


@dataclass
class _PendingCall:
    """A call awaiting its matching result (or EOF drain)."""

    name: str
    input_chars: int
    session_id: str
    ts: str
    usage: dict[str, object] | None
    usage_provenance: UsageProvenance
    model: str | None
    raw_input: str | None = None
    turn_key: str | None = None

    def finish(
        self,
        *,
        agent: str,
        source: str,
        project: str,
        output_chars: int,
        error: str | None = None,
        result_source: str | None = None,
        no_result: bool = False,
    ) -> ToolCall:
        """Emit the joined (or EOF-unmatched) `ToolCall` for this pending entry."""
        return ToolCall(
            agent=agent,
            source=source,
            project=project,
            name=self.name,
            input_chars=self.input_chars,
            output_chars=output_chars,
            session_id=self.session_id,
            ts=self.ts,
            usage=self.usage,
            usage_provenance=self.usage_provenance,
            duration_ms=None,
            error=error,
            model=self.model,
            no_result=no_result,
            result_source=result_source,
            is_deferral=self.name in DEFERRAL_TOOL_NAMES,
            is_subagent_fanout=self.name in SUBAGENT_TOOL_NAMES,
            raw_input=self.raw_input,
            turn_key=self.turn_key,
        )


def _drain_pending(
    pending: dict[str, _PendingCall],
    *,
    agent: str,
    source: str,
    project: str,
) -> list[ToolCall]:
    """S6: unmatched calls at EOF are kept with `no_result=True`, never dropped."""
    return [
        call.finish(
            agent=agent,
            source=source,
            project=project,
            output_chars=0,
            no_result=True,
        )
        for call in pending.values()
    ]


class TranscriptParser(ABC):
    """Interpretation. Knows nothing about acquisition."""

    schema_tag: ClassVar[str]

    @classmethod
    @abstractmethod
    def claims_line(cls, entry: dict[str, object]) -> bool:
        """True if `entry` is discriminating evidence for this schema."""

    @abstractmethod
    def parse(
        self, lines: Iterable[str], *, agent: str, source: str, project: str
    ) -> ParseResult: ...


def _join_results(
    entry: dict[str, object],
    content: object,
    pending: dict[str, _PendingCall],
    *,
    agent: str,
    source: str,
    project: str,
) -> list[ToolCall]:
    """Match this entry's `tool_result` blocks against pending calls and finish them.

    A `None` block stands for the top-level `toolUseID` shape, which carries the join
    key on the entry rather than in a content block. Results whose id was never pending
    are dropped: a result with no `tool_use` is not a call this session made.
    """
    result_blocks: list[dict[str, object] | None] = []
    if isinstance(content, list):
        result_blocks = [
            block
            for block in content
            if isinstance(block, dict) and block.get("type") == "tool_result"
        ]
    if not result_blocks and "toolUseID" in entry:
        result_blocks = [None]

    calls: list[ToolCall] = []
    for result_block in result_blocks:
        result_id = _result_id(entry, result_block)
        if result_id is None or result_id not in pending:
            continue
        payload, payload_source = _result_payload(entry, result_block)
        pending_call = pending.pop(result_id)
        error = None
        if isinstance(result_block, dict) and result_block.get("is_error"):
            error = "tool_error"
        calls.append(
            pending_call.finish(
                agent=agent,
                source=source,
                project=project,
                output_chars=result_len(payload),
                error=error,
                result_source=payload_source,
            )
        )
    return calls


def _result_id(entry: dict[str, object], block: dict[str, object] | None) -> str | None:
    """Join key (S1): block-local `tool_use_id` first, else top-level `toolUseID`."""
    if block is not None:
        block_id = block.get("tool_use_id")
        if isinstance(block_id, str):
            return block_id
    top_level_id = entry.get("toolUseID")
    return top_level_id if isinstance(top_level_id, str) else None


def _result_payload(
    entry: dict[str, object], block: dict[str, object] | None
) -> tuple[object, str | None]:
    """Payload resolution (S2): block-local `content` wins over top-level `toolUseResult`."""
    if block is not None and "content" in block:
        return block["content"], "block_local"
    if "toolUseResult" in entry:
        return entry["toolUseResult"], "top_level"
    return None, None


class ClaudeParser(TranscriptParser):
    """Claude Code / cowork JSONL: `tool_use` blocks joined to `tool_result` by id.

    `cowork` emits this schema too. That is why detection is by payload, not by
    producer: one parser, two agents, zero registry entries for either name.
    """

    schema_tag: ClassVar[str] = "claude"

    @classmethod
    def claims_line(cls, entry: dict[str, object]) -> bool:
        # Every claude/cowork control and message record carries `sessionId`.
        # `tool_use` itself is NOT a usable discriminator: line 0 is a
        # `last-prompt` / `mode` record, and a session that used no tools has
        # no `tool_use` block anywhere.
        #
        # `version` excludes hermes trace exports, which are claude-SHAPED but
        # have a different producer and different guarantees. Detection asserts
        # exactly one parser claims a line, so this predicate must not overlap
        # HermesTraceParser's.
        return "sessionId" in entry and entry.get("version") != HERMES_TRACE_VERSION

    @classmethod
    def _provenance(cls, usage: object) -> UsageProvenance:
        """Overridden by producers that know why usage is absent (S29).

        A classmethod, not a ClassVar: a ClassVar would need a `None` sentinel on
        ClaudeParser meaning "infer per row", reintroducing a null with two
        meanings inside the design meant to eliminate one.
        """
        return (
            UsageProvenance.PRESENT
            if isinstance(usage, dict)
            else UsageProvenance.ABSENT_UNEXPECTED
        )

    def _enqueue_tool_uses(
        self,
        pending: dict[str, _PendingCall],
        content: object,
        message: object,
        *,
        session_id: str,
        ts: str,
        turn_key: str | None,
        keep_raw_input: bool,
        track_turns: bool,
    ) -> None:
        """Enqueue this entry's `tool_use` blocks against their ids, awaiting a result."""
        if not isinstance(content, list):
            return
        for tool_use_block in content:
            if not isinstance(tool_use_block, dict):
                continue
            if tool_use_block.get("type") != "tool_use":
                continue
            if track_turns and turn_key is None:
                # User-side or non-assistant content: probe mode skips.
                continue
            tool_use_id = tool_use_block.get("id")
            name = tool_use_block.get("name")
            if not isinstance(tool_use_id, str) or not isinstance(name, str):
                continue
            usage = message.get("usage") if isinstance(message, dict) else None
            model = message.get("model") if isinstance(message, dict) else None
            raw_input = json.dumps(tool_use_block.get("input")) if keep_raw_input else None
            pending[tool_use_id] = _PendingCall(
                name=name,
                input_chars=result_len(tool_use_block.get("input")),
                session_id=session_id,
                ts=ts,
                usage=usage if isinstance(usage, dict) else None,
                usage_provenance=self._provenance(usage),
                model=model if isinstance(model, str) else None,
                raw_input=raw_input,
                turn_key=turn_key,
            )

    def parse(
        self,
        lines: Iterable[str],
        *,
        agent: str,
        source: str,
        project: str,
        keep_raw_input: bool = False,
        track_turns: bool = False,
    ) -> ParseResult:
        """Join tool_use blocks to their results, streaming.

        Malformed/partial JSON lines are counted and skipped, never fatal (S5). A
        `tool_use` with no matching result by end-of-input is kept with
        `output_chars=0, no_result=True` rather than dropped (S6). `duration_ms`
        is always `None`: raw Claude Code JSONL carries no per-tool-call duration
        field to derive it from.

        `keep_raw_input` (CQ 7.1) stamps `ToolCall.raw_input` with `json.dumps` of
        the tool input so probe matching can reuse this pass.

        `track_turns` (CQ 7.1 / S26) keys assistant emissions by `requestId`,
        fills `ParseResult.turns`, and stamps `ToolCall.turn_key`. When set,
        only assistant-message `tool_use` blocks are enqueued (probe semantics).
        """
        pending: dict[str, _PendingCall] = {}
        calls: list[ToolCall] = []
        turns: dict[str, TurnStats] = {}
        # S39 / CQ 1.2: session-grain usage summed over every message that carries
        # `usage`, not only tool_use turns — assistant turns without tools still bill.
        tally = _UsageTally()

        records = JsonLines(lines)
        for entry in records:

            message = entry.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            session_id = entry.get("sessionId")
            ts = entry.get("timestamp")
            session_id_str = session_id if isinstance(session_id, str) else ""
            ts_str = ts if isinstance(ts, str) else ""

            _account_usage(tally, entry, message)

            turn_key = _track_turn(turns, entry, message, content, track_turns=track_turns)

            self._enqueue_tool_uses(
                pending,
                content,
                message,
                session_id=session_id_str,
                ts=ts_str,
                turn_key=turn_key,
                keep_raw_input=keep_raw_input,
                track_turns=track_turns,
            )
            calls.extend(
                _join_results(
                    entry, content, pending, agent=agent, source=source, project=project
                )
            )

        calls.extend(
            _drain_pending(pending, agent=agent, source=source, project=project)
        )
        if tally.usage_messages == 0:
            return ParseResult(calls=calls, malformed=records.malformed, turns=turns)
        return ParseResult(
            calls=calls,
            malformed=records.malformed,
            session_cache_read_tokens=tally.cache_read,
            session_cache_creation_tokens=tally.cache_creation,
            session_input_tokens=tally.input_tokens,
            session_output_tokens=tally.output_tokens,
            session_usage_messages=tally.usage_messages,
            usage_by_branch=tally.by_branch,
            detached_usage_by_cwd=tally.detached_by_cwd,
            usage_by_model=tally.by_model,
            turns=turns,
        )


class CodexParser(TranscriptParser):
    """codex JSONL: `response_item` records joined on `payload.call_id` (TB-12).

    A well-formed schema that shares nothing with claude's. Three call shapes join
    to three output shapes on `call_id` -- never `tool_use_id`, which is why a
    claude-only parser once read 60 codex sessions as 2089 dropped calls and a
    healthy zero. See `CALL_SHAPES`: the shapes agree on `call_id` and on nothing
    else, so each needs its own input field and its own name source.

    Two fields are session-scoped rather than call-scoped and must be carried
    forward as the transcript streams:

      * `session_id` comes from the first `session_meta`'s `id` -- the rollout's
        own identity. NOT `payload.session_id`, which is absent from older
        rollouts and names the parent thread in a subagent rollout.
      * `model` lives on `turn_context` and may change between turns, so a call
        is attributed to the last `turn_context` that preceded it.

    `web_search_call` is not JOINED as a call: it carries no `call_id` and has no
    matching output record, so this parser's key cannot reach it. But it is a real
    tool call, so it is counted in `ParseResult.unjoinable` by kind (S38, TB-24) and
    surfaced in the report Summary -- named, not silently dropped, and not faked into
    a `no_result` orphan that would inflate codex's call count.

    codex reports token usage as per-TURN `token_count` events. A turn routinely
    contains several tool calls, so those totals cannot be divided across calls
    without inventing an attribution the producer never made. Usage is therefore
    ABSENT_BY_SCHEMA (S29) -- a producer assertion, not a failure to look.

    There is likewise no per-call error channel: codex encodes exit status inside
    the output TEXT ("Process exited with code 1"), and `custom_tool_call.status`
    is `completed` even for a tool that failed. `error` is always None rather than
    guessed from prose.
    """

    schema_tag: ClassVar[str] = "codex"

    # Every top-level record kind codex emits. Disjoint from claude's
    # user/assistant/system/summary, and codex never carries `sessionId`.
    RECORD_TYPES: ClassVar[frozenset[str]] = frozenset(
        {"session_meta", "response_item", "event_msg", "turn_context", "compacted"}
    )

    # The three paired call shapes, which agree on `call_id` and on nothing else.
    # Each row is (payload field holding the input, fixed name or None to read
    # `payload.name`). Collapsing these into one rule drops data every time:
    #   * reading `arguments` for custom_tool_call zeroes every apply_patch's size
    #   * requiring `payload.name` skips tool_search_call, which has no name field
    CALL_SHAPES: ClassVar[dict[str, tuple[str, str | None]]] = {
        "function_call": ("arguments", None),
        "custom_tool_call": ("input", None),
        # `ToolSearch` is the synthetic name stamped for nameless tool_search_call
        # records so DEFERRAL_TOOL_NAMES (and thus is_deferral) matches at emit.
        "tool_search_call": ("arguments", "ToolSearch"),
    }

    # Output shape -> the payload field holding the result. tool_search returns a
    # `tools` list; the other two return an `output` string.
    OUTPUT_FIELDS: ClassVar[dict[str, str]] = {
        "function_call_output": "output",
        "custom_tool_call_output": "output",
        "tool_search_output": "tools",
    }

    # Record kinds that are real tool calls but carry no `call_id` and have no
    # paired output, so this parser's join key cannot reach them. Counted as
    # `ParseResult.unjoinable` rather than dropped, so codex's ~4% web-search
    # undercount is named in the Summary, not silently absent (S38, TB-24).
    UNJOINABLE_TYPES: ClassVar[frozenset[str]] = frozenset({"web_search_call"})

    @classmethod
    def claims_line(cls, entry: dict[str, object]) -> bool:
        # A positive declaration: codex names its record kind in top-level `type`
        # and always pairs it with a `payload` object.
        return entry.get("type") in cls.RECORD_TYPES and isinstance(
            entry.get("payload"), dict
        )

    def _absorb_response_item(
        self,
        payload: dict[str, object],
        pending: dict[str, _PendingCall],
        unjoinable: dict[str, int],
        *,
        session_id: str,
        ts: str,
        model: str | None,
        agent: str,
        source: str,
        project: str,
    ) -> list[ToolCall]:
        """Enqueue a call shape or finish a pending one, keyed on `payload.call_id`.

        Returns the calls this record completed -- at most one, and none for a record
        that opens a call or carries no usable join key.
        """
        payload_type = payload.get("type")

        if isinstance(payload_type, str) and payload_type in self.UNJOINABLE_TYPES:
            # A real tool call with no `call_id` and no paired output. Count it
            # by kind before the join guard below (which would silently drop it)
            # so the Summary can name the gap rather than report a silent zero.
            unjoinable[payload_type] = unjoinable.get(payload_type, 0) + 1
            return []

        call_id = payload.get("call_id")
        if not isinstance(call_id, str):
            return []

        if payload_type in self.CALL_SHAPES:
            input_field, fixed_name = self.CALL_SHAPES[payload_type]
            name = fixed_name if fixed_name is not None else payload.get("name")
            if not isinstance(name, str):
                return []
            pending[call_id] = _PendingCall(
                name=name,
                input_chars=result_len(payload.get(input_field)),
                session_id=session_id,
                ts=ts,
                usage=None,
                usage_provenance=UsageProvenance.ABSENT_BY_SCHEMA,
                model=model,
            )
            return []

        if payload_type in self.OUTPUT_FIELDS and call_id in pending:
            output_field = self.OUTPUT_FIELDS[payload_type]
            pending_call = pending.pop(call_id)
            return [
                pending_call.finish(
                    agent=agent,
                    source=source,
                    project=project,
                    output_chars=result_len(payload.get(output_field)),
                    result_source="payload",
                )
            ]
        return []

    def parse(
        self, lines: Iterable[str], *, agent: str, source: str, project: str
    ) -> ParseResult:
        """Join calls to their outputs on `call_id`, streaming.

        Mirrors ClaudeParser's contract: malformed lines are counted and skipped,
        never fatal (S5); a call with no matching output by end-of-input is kept
        with `output_chars=0, no_result=True` rather than dropped (S6).
        """
        pending: dict[str, _PendingCall] = {}
        calls: list[ToolCall] = []
        unjoinable: dict[str, int] = {}
        session_id = ""
        model: str | None = None

        records = JsonLines(lines)
        for entry in records:

            payload = entry.get("payload")
            if not isinstance(payload, dict):
                continue
            kind = entry.get("type")

            if kind == "session_meta":
                # `payload.id` is the rollout's own identity. `payload.session_id` is
                # absent from older rollouts (118 of 183 in the local archive) and, in
                # a subagent rollout, names the PARENT thread -- keying on it collapses
                # subagents into their parent. Only the first record establishes
                # identity; a `compacted` session emits a second one.
                if not session_id:
                    found_id = payload.get("id") or payload.get("session_id")
                    if isinstance(found_id, str):
                        session_id = found_id
                continue

            if kind == "turn_context":
                found_model = payload.get("model")
                if isinstance(found_model, str):
                    model = found_model
                continue

            if kind != "response_item":
                continue

            ts = entry.get("timestamp")
            calls.extend(
                self._absorb_response_item(
                    payload,
                    pending,
                    unjoinable,
                    session_id=session_id,
                    ts=ts if isinstance(ts, str) else "",
                    model=model,
                    agent=agent,
                    source=source,
                    project=project,
                )
            )

        calls.extend(
            _drain_pending(pending, agent=agent, source=source, project=project)
        )
        return ParseResult(calls=calls, malformed=records.malformed, unjoinable=unjoinable)


class HermesTraceParser(ClaudeParser):
    """`hermes sessions export --format trace`: the claude schema, a different producer.

    Inherits the entire parse path -- the export really is claude-shaped, which is
    why a lone ClaudeParser once swallowed it silently (TB-18). What differs is the
    guarantee: the trace serializer drops `message.usage` and `requestId`, so every
    call it yields has an unmeasurable usage channel. Because the producer declares
    itself in `version`, this parser can name the cause rather than merely observe
    the absence.

    `requestId` is likewise absent. That is `probe.py`'s problem, not this parser's;
    see S30.
    """

    schema_tag: ClassVar[str] = "hermes-trace"

    @classmethod
    def claims_line(cls, entry: dict[str, object]) -> bool:
        return "sessionId" in entry and entry.get("version") == HERMES_TRACE_VERSION

    @classmethod
    def _provenance(cls, usage: object) -> UsageProvenance:
        # Unconditional: trace never carries usage, so this must not consult the value.
        return UsageProvenance.ABSENT_BY_EXPORT
