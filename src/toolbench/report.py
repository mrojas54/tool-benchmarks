"""Markdown report rendering and corpus fingerprinting (S14, S15, S36, TB-22)."""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass

from toolbench.reducer import OVERSIZED_OUTPUT_TOKENS, AgentStats, Reducer, RunStats
from toolbench.run_manifest import RunManifest
from toolbench.sources import AgentCensus, SkipReason, SkipRecord

# Ratio of the largest per-agent sampling fraction to the smallest, above which
# cross-agent numbers stop being comparable and the report says so. Arbitrary but
# STATED -- and it does NOT only fire when a `--limit` actually truncated the corpus.
# There are two independent causes. (1) `--limit` truncation, applied unevenly across
# agents because it slices the archive in recency order. (2) Per-agent SKIP ATTRITION:
# `stats.sessions` (the numerator, from `reducer.agents`) counts sessions that were
# DISCOVERED *and* PARSED, so an agent that lost a disproportionate share to any
# `SkipReason` bucket (dead index entries, non-transcript/binary exports, unknown
# schemas) moves its own fraction with no `--limit` in play at all. The census now
# inheriting the SAME --include-* population filters the numerator does (TB-33
# Finding 1) rules out ONE historical false-positive source (an agent's own
# child/parent ratio skewing the denominator) -- it does not make attrition
# impossible. Both causes are real, and each has its OWN observable signal, so
# `_sampling_notes` is handed both and names only what it can see (TB-33 Finding 4):
# `skips` is non-empty iff attrition happened, and `limit_truncated` is true iff discovery
# WATCHED the limit cut the listing short -- false iff it watched and saw it cut nothing,
# and None iff it looked and the source could not tell it (roborev #103; a failed check is
# not a negative result). Not `limit is not None` -- that says a flag was
# passed, not that it bit, and `--limit 9000` over an 8778-session archive bites nothing
# (roborev #98/#101). That is a 2x2, not a 1x2. Deriving the limit from `skips` alone
# -- "no skips, therefore --limit" -- was a false cause AND a false remedy in the case
# that matters most: an `--all` run (no limit, no skips) with a spread was told to
# "re-run without `--limit`", i.e. to remove a flag it never passed. A cause is only
# named here when its own signal says so; when neither signal fires, the spread is real
# and the line says the window itself is uneven rather than inventing a remedy.
SPREAD_THRESHOLD = 4.0


def _sampled_cell(scanned: int, total: int | None, unavailable: bool) -> str:
    """One agent's `sampled` cell: the numerator, its denominator, and the fraction."""
    if unavailable:
        return "unknown"
    if total is None:
        # Scanned, but absent from the census universe -- i.e. an agent the child-excluded
        # probe never saw. `residual` names it in aggregate; this names it in place.
        return f"{scanned} of unknown"
    if total == 0:
        # `scanned` is NOT dropped here: an agent can be seen in the probe listing and
        # then report total=0 from the later scoped call (the two are separate,
        # non-atomic agentsview invocations). Printing "0 of 0" over a nonzero
        # `scanned` would be the exact silent zero this ticket exists to close.
        return f"{scanned} of 0"
    # NOT clamped to 100%: `scanned` and `total` come from separate, non-atomic
    # agentsview calls (the full listing vs. the `--limit 1` census probe), so a session
    # created between the two calls can leave scanned > total and print e.g. "5 of 2
    # (250.0%)". That is a visible bug report -- something drifted between the calls --
    # and clamping it to 100% would silently launder that signal into a lie.
    return f"{scanned} of {total} ({scanned / total * 100:.1f}%)"


def _sampling_spread(reducer: Reducer, census: AgentCensus) -> float | None:
    """max/min sampling fraction across agents with >= 1 scanned session.

    Agents with zero scanned sessions are excluded: their fraction is 0, which would send
    the ratio to infinity and drown the real signal. They are disclosed by name instead.
    """
    fractions = [
        stats.sessions / total
        for agent, stats in reducer.agents.items()
        if stats.sessions and (total := census.totals.get(agent))
    ]
    if len(fractions) < 2:
        return None
    return max(fractions) / min(fractions)


def _apportionment(
    reducer: Reducer,
    census: AgentCensus,
    skips: list[SkipRecord],
    sampled_by_agent: dict[str, int],
    limit: int | None,
    limit_truncated: bool | None,
) -> list[str]:
    """Split each agent's archive into pulled, never-pulled, and lost-in-the-parser (TB-35).

    Naming both causes is not apportioning between them. "`--limit` was applied AND 40
    sessions were skipped" leaves the reader unable to act: is codex's 21.9% an artifact of
    the limit, or did its archive mostly die in the parser? Those have different remedies,
    and only a per-agent split can tell them apart.

    Every number rests on its OWN observed signal -- `census.totals` (a scoped `--limit 1`
    count read) for the archive, the POST-`filter_subagents` ref count for what this run
    pulled, `SkipRecord` for attrition. In particular the remainder is `total - sampled`,
    never `total - reached - skipped`: a ref that parses to zero calls produces neither a
    reducer session nor a `SkipRecord`, so that second form would quietly bill real sessions
    to truncation. A ref was either pulled or it was not, and that is what we count.

    The remainder is named as `--limit` truncation ONLY when discovery OBSERVED the limit
    cutting the listing short (`limit_truncated`) -- never merely because a limit was passed
    (roborev #98/#101). `--limit 9000` over an 8778-session archive stops nothing, and
    without a bite `_agentsview_pages` drains its cursor to exhaustion, so a remainder there
    cannot BE truncation: it is drift between the census call and the listing. Calling it
    truncation would be the same inference-from-absence this module keeps deleting.

    `limit_truncated is None` is the third answer: discovery ASKED and the source could not
    tell it (roborev #103). That is not `False`. `False` licenses "the limit truncated
    nothing" -- a claim resting on a measurement nobody managed to take -- so a `None` gap
    is left unattributed and the missing check is named instead.

    The probe only ever speaks to a POSITIVE remainder, though, and the sign is checked first
    (roborev #106). Truncation removes refs from the listing, so it shrinks `sampled` and can
    only push `total - sampled` UP; a NEGATIVE remainder -- an excess, more refs held than the
    census counted -- is therefore something truncation cannot produce, whatever the probe
    said or failed to say. Excesses are drift, full stop, and are reported without any claim
    about whether the limit bit. Both directions of that claim were wrong: a stale, low census
    can pair an excess with a truncation the run really did OBSERVE (the drift wording used to
    deny it outright), and a failed probe cannot be pressed into the same denial from the
    other side.

    Keyed by (agent, reason), not by reason alone: the remedy differs by reason.
    UNKNOWN_SCHEMA attrition closes the day someone writes a parser; MISSING_SOURCE
    attrition never closes, because the transcripts are gone. `tally_skips` collapses that
    distinction away, which is exactly why it is not used here.
    """
    by_agent_reason: Counter[tuple[str, SkipReason]] = Counter((s.agent, s.reason) for s in skips)
    lines = [
        "  - Apportionment (each number observed on its own signal; none inferred from the "
        "absence of another):"
    ]
    for agent in sorted(census.totals):
        total = census.totals[agent]
        if total <= 0:
            continue
        sampled = sampled_by_agent.get(agent, 0)
        remainder = total - sampled
        if remainder < 0:
            # An EXCESS, not a gap: the listing outran the census and we hold MORE refs than
            # the archive count. Truncation only ever REMOVES refs from the listing, which
            # shrinks `sampled` and so can only push this number UP -- it cannot ADD the refs
            # an excess is made of. So truncation is ruled out here by ARITHMETIC, before any
            # probe is consulted, and the probe's answer is immaterial (roborev #106).
            #
            # Which is why this branch says NOTHING about whether the limit bit. It does not
            # need to, and it has not earned it: a stale, low census can put a real, PROBED
            # truncation on the same line as an excess (this branch used to answer that by
            # printing "`--limit N` truncated nothing" -- denying a signal the run measured),
            # while a FAILED probe cannot be talked into that same claim from the other side.
            pulled = (
                f"{sampled} sampled, {abs(remainder)} more than the census counted (drift "
                "between the census call and the listing; truncation removes refs and so "
                "cannot produce an excess)"
            )
        elif limit_truncated is None and remainder > 0:
            # Discovery asked whether the limit left a session behind and the source failed
            # to answer. The gap is real and stated; what caused it is the one thing this
            # run may not name -- not even to rule truncation OUT.
            pulled = (
                f"{sampled} sampled, {abs(remainder)} unattributed (the check for a session "
                f"beyond `--limit {limit}` failed, so this run cannot say whether the limit "
                "cut the listing short)"
            )
        elif limit_truncated and remainder > 0:
            pulled = f"{sampled} sampled, so {remainder} never pulled (`--limit {limit}` truncation)"
        elif remainder > 0:
            # A real gap under a limit that was OBSERVED not to bite (or no limit at all).
            # Truncation is ruled out by its own signal, so the gap is named as the drift it
            # is rather than blamed on the nearest flag. Both halves of `why` are licensed:
            # `False` is a measurement that came back, not one that went missing.
            why = (
                " -- no `--limit` was applied"
                if limit is None
                else f" -- `--limit {limit}` truncated nothing"
            )
            pulled = (
                f"{sampled} sampled, {abs(remainder)} unaccounted (drift between the census "
                f"call and the listing, NOT truncation{why})"
            )
        else:
            pulled = f"{sampled} sampled, none lost to the window"
        clauses = [f"{agent}: {total} in archive; {pulled}"]

        reasons = [(r, n) for (a, r), n in by_agent_reason.items() if a == agent]
        if reasons:
            named = ", ".join(
                f"{n} {r.value}" for r, n in sorted(reasons, key=lambda kv: (-kv[1], kv[0].value))
            )
            lost = sum(n for _, n in reasons)
            clauses.append(f"of the {sampled} sampled, {lost} lost to attrition ({named})")

        reached = reducer.agents.get(agent, AgentStats()).sessions
        clauses.append(f"{reached} reached the table")
        lines.append("    - " + "; ".join(clauses) + ".")
    return lines


def _zero_session_notes(
    reducer: Reducer,
    census: AgentCensus,
    skips: list[SkipRecord],
) -> list[str]:
    """Why each `sessions == 0` row is zero, told apart by its own signal (TB-33 Finding 2).

    An agent nobody looked at and an agent whose every sampled session failed to parse both
    land at zero. Calling the second one "not reached" says we never looked, when in fact we
    looked and everything we opened broke -- so the two get separate notes, keyed on whether
    the agent owns any `SkipRecord`.
    """
    # Per-agent, straight off the raw records -- `tally_skips` would collapse these to
    # dict[SkipReason, int] and destroy exactly the agent identity this needs, so it is
    # deliberately not used here.
    skipped_by_agent = Counter(s.agent for s in skips)
    zero_session = sorted(
        agent
        for agent, total in census.totals.items()
        if total > 0 and reducer.agents.get(agent, AgentStats()).sessions == 0
    )
    never_looked = [a for a in zero_session if not skipped_by_agent[a]]
    all_skipped = [a for a in zero_session if skipped_by_agent[a]]

    notes: list[str] = []
    if never_looked:
        named = ", ".join(f"{a} ({census.totals[a]} sessions)" for a in never_looked)
        notes.append(
            f"- Present in the archive, not reached by this window: {named}. Their rows are "
            "zeros because we did not look, not because they did no work."
        )
    if all_skipped:
        # `all_skipped` is non-empty only when `skips` is, and `render_report` renders the
        # tally `if skips:` -- so this pointer always resolves to something on the page.
        named = ", ".join(
            f"{a} ({skipped_by_agent[a]} skipped of {census.totals[a]} in archive)"
            for a in all_skipped
        )
        notes.append(
            f"- Reached, but every session sampled from them was skipped: {named}. Their rows "
            "are zeros because everything this window opened failed to parse or export, NOT "
            'because we did not look -- see the "Skipped by reason" tally below.'
        )
    return notes


def _spread_cause_note(
    preamble: str,
    skips: list[SkipRecord],
    limit: int | None,
    limit_truncated: bool | None,
) -> str:
    """Name the causes of an uneven spread, each ONLY on its own observed signal.

    `limit_truncated` -- OBSERVED at discovery, not read off the flag -- for truncation, a
    non-empty `skips` for attrition. Four cases plus the unobservable one, and the report
    earns every word of each (TB-33 Finding 4).

    `limit is not None` is NOT that signal (roborev #98/#101). It says a flag was passed,
    not that it cut anything: `--limit 9000` over an 8778-session archive truncates nothing,
    and blaming it would be the same inference-from-absence this module keeps deleting, one
    level up.
    """
    n = len(skips)
    were = f"{n} session{'s' if n != 1 else ''} {'were' if n != 1 else 'was'} skipped"
    tally = 'see the Summary\'s "Skipped by reason" tally below'
    # Why truncation is off the table, when it is -- said out loud, so the reader can
    # see the signal rather than a silence where a cause should be.
    no_truncation = (
        "no `--limit` was applied"
        if limit is None
        else f"`--limit {limit}` was applied but truncated nothing (the corpus was "
        "smaller than the limit)"
    )
    if limit_truncated is None:
        # Discovery ASKED whether the limit cut the listing short and the source could
        # not answer (roborev #103). A check that failed is not a check that said no, so
        # neither "the limit bit" nor `no_truncation` is available -- and this branch
        # exists precisely so the `elif skips:` and `else:` arms below, both of which
        # assert `no_truncation`, can never be reached on an unobserved signal.
        attrition = (
            f"{were.capitalize()} this run ({tally}), so attrition is one live cause; "
            "whether the limit is a second, this run cannot say."
            if skips
            else "No sessions were skipped this run, which rules attrition out -- but "
            "the one remaining cause this report can name is exactly the one it could "
            "not check."
        )
        return (
            preamble + f" Whether `--limit {limit}` cut the listing short could not be "
            f"observed: the check for a session beyond the limit failed. {attrition} "
            "Re-run without `--limit` for a table that needs no such check."
        )
    if limit_truncated and not skips:
        # Attrition ruled out by the empty skip list, truncation confirmed by a ref the
        # limit left behind. Both halves observed, so the remedy is real: drop the limit.
        return (
            preamble + f" No sessions were skipped this run, which rules out skip "
            f"attrition, and `--limit {limit}` cut the listing short: the spread comes "
            "from that limit truncating the corpus unevenly across agents. Re-run "
            "without `--limit` for a like-for-like table."
        )
    if limit_truncated:
        # Both signals fire. Name both, promise neither remedy alone -- dropping the
        # limit would not budge the attrition half.
        return (
            preamble + f" Both causes are live: `--limit {limit}` cut the listing short "
            f"AND {were} this run ({tally}). Re-running without `--limit` is not "
            "guaranteed to give a like-for-like table, since the attrition would "
            "survive it."
        )
    if skips:
        # Truncation ruled out by its own signal rather than assumed away -- either no
        # limit was passed, or one was and it never bit. Attrition is what is left.
        return (
            preamble + f" {no_truncation.capitalize()}, which rules out limit truncation, "
            f"and {were} this run: the spread comes from per-agent skip attrition "
            f"({tally})."
        )
    # Neither signal fired, so neither named cause is available -- and the honest
    # move is to say the spread is real rather than pin it on the nearest flag.
    # This is the case the old one-armed branch got wrong: it reached here with an
    # empty skip list and told an `--all` run to "re-run without `--limit`".
    return (
        preamble + f" Neither of the causes this report can name explains it: "
        f"{no_truncation} and no sessions were skipped. The spread is in the "
        "window itself -- the sessions it reached are a different fraction of each "
        "agent's archive (a `--since` cutoff, say, or drift between discovery and "
        "the census). There is no flag to drop; the unevenness is real."
    )


def _sampling_notes(
    reducer: Reducer,
    census: AgentCensus,
    skips: list[SkipRecord],
    limit: int | None,
    limit_truncated: bool | None = False,
    sampled_by_agent: dict[str, int] | None = None,
) -> list[str]:
    """Disclosure that belongs BESIDE the table, not forty lines below it (TB-33).

    A reader forming a calls/session ratio across two rows never scrolls to the Summary,
    so the qualification has to sit where the comparison is made.

    `skips` and `limit` are the two independent signals behind every claim made here, and
    NEITHER is inferred from the other. `skips` carries per-record `agent` identity, which
    is what lets a zero-session row say WHY it is zero: an agent nobody looked at and an
    agent whose every sampled session failed to parse both land at `sessions == 0`, and
    calling the second one "not reached" tells the reader we never looked when in fact we
    looked and everything we opened broke (TB-33 Finding 2). `limit` is what lets the
    uneven-sampling line name `--limit` as a cause only when a `--limit` was actually
    passed, instead of concluding it from an empty skip list (TB-33 Finding 4).
    """
    if census.unavailable_reason is not None:
        return [
            f"- Sampling fractions unavailable: {census.unavailable_reason}. Each row above "
            "may rest on a different fraction of its agent's archive; this run cannot say."
        ]

    notes: list[str] = _zero_session_notes(reducer, census, skips)

    spread = _sampling_spread(reducer, census)
    if spread is not None and spread >= SPREAD_THRESHOLD:
        preamble = (
            f"- **Sampling is uneven ({spread:.1f}x spread).** Each row is a different "
            "fraction of a different-sized population, so any ratio formed ACROSS rows "
            "(calls/session, tokens/call, error rate) mixes sampling depth into the "
            "comparison and is not comparable."
        )
        notes.append(_spread_cause_note(preamble, skips, limit, limit_truncated))
        # Naming the causes is not splitting the spread between them (TB-35). `None` is the
        # typed ABSENCE of per-agent ref counts -- a caller that did not record them gets no
        # apportionment rather than one reconstructed from reached+skipped, which would bill
        # every zero-call session to truncation.
        if sampled_by_agent is not None:
            notes.extend(
                _apportionment(reducer, census, skips, sampled_by_agent, limit, limit_truncated)
            )

    if census.residual > 0:
        notes.append(
            f"- Reconciliation: {census.residual} archive sessions belong to no agent we "
            "enumerated. The census universe comes from the child-excluded probe listing, "
            "so an agent whose sessions are ALL children is invisible to it -- the "
            "denominators above are incomplete."
        )
    return notes


@dataclass(frozen=True)
class CorpusFingerprint:
    """Identity of the scanned corpus (TB-22, S36).

    A `digest` over a per-session *signature* for every scanned session -- the
    sessions that actually produced the report's numbers -- plus their `count`.
    Two runs whose fingerprints match scanned the same sessions with the same
    content, so a numeric delta between their reports is attributable to code,
    not to the corpus moving underneath.

    The signature carries both mechanisms the corpus drifts by (see the ticket):
    a session's identity catches the sliding-window TAIL DELETION (a transcript
    ages out and its id leaves the set), and its call and malformed-line counts
    catch the live session's APPEND (transcripts are append-only, so both counts
    are exact proxies for content growth -- including an append that lands as a
    malformed line rather than a new valid call). An id-only digest, or one
    folding calls alone, would match across an append while a rendered number
    moved and falsely reassure a reader diffing the two reports -- the one outcome
    the ticket says must not survive.

    The scanned set, not the discovered set, is the basis: a discovered-set
    digest could match while transcripts slid scanned->skipped. The count travels
    alongside so a hash collision cannot hide a size change.
    """

    digest: str
    count: int


def corpus_fingerprint(signatures: Iterable[str]) -> CorpusFingerprint:
    """Order-independent fingerprint of a set of per-session signatures (S36).

    Sorted before hashing so discovery/paging order can never move the digest --
    only the membership or content of the scanned set can. `session_signature`
    builds the per-session strings; this stays a pure set-hash so its callers
    decide what a signature contains (the manifest freezes identity alone).
    """
    items = sorted(signatures)
    h = hashlib.sha256()
    for sig in items:
        h.update(sig.encode("utf-8"))
        h.update(b"\n")
    return CorpusFingerprint(digest=h.hexdigest()[:16], count=len(items))


def session_signature(
    session_id: str, call_count: int, malformed: int, unjoinable: int = 0
) -> str:
    """One scanned session's fingerprint contribution: identity + content (S36).

    Tab-joins the id with every number the Summary renders for this session's
    content -- its call count, its malformed-line count, and its unjoinable-record
    count -- so a session that grows moves the corpus fingerprint even though its id
    is unchanged (append-only transcripts -> every count is exact). Folding
    `call_count` alone would miss an append that lands as a malformed line;
    likewise, folding only calls and malformed would miss an appended
    `web_search_call`, which moves "Unjoinable tool records" while `len(calls)` and
    "Malformed lines" stay put -- and the digest would falsely match while a rendered
    number differs, the one outcome S36 forbids (TB-24).
    """
    return f"{session_id}\t{call_count}\t{malformed}\t{unjoinable}"


def tally_skips(skips: Iterable[SkipRecord]) -> dict[SkipReason, int]:
    """Count skips per reason. Answers "how many have no parser?" from typed data."""
    return dict(Counter(s.reason for s in skips))


def _top_offender(by_tool: dict[str, int]) -> tuple[str, int] | None:
    """Highest count, ties broken alphabetically so the report is deterministic."""
    if not by_tool:
        return None
    return min(by_tool.items(), key=lambda kv: (-kv[1], kv[0]))


def _callout(label: str, count: int, total_calls: int, by_tool: dict[str, int]) -> str:
    """Render one callout as `N of M calls (P%)`, naming the worst tool."""
    share = (count / total_calls * 100) if total_calls else 0.0
    line = f"- {label}: {count} of {total_calls} calls ({share:.1f}%)"
    top = _top_offender(by_tool)
    if count and top is not None:
        line += f"; top: {top[0]} ({top[1]})"
    return line


def _reasons_by_count(skips: list[SkipRecord]) -> list[tuple[SkipReason, int]]:
    """Skip reasons highest-count-first; ties break on the reason's value so the
    histogram is deterministic."""
    tally = tally_skips(skips)
    return sorted(tally.items(), key=lambda kv: (-kv[1], kv[0].value))


def _agentsview_timeout_note(timeout: float | None, skips: list[SkipRecord]) -> str | None:
    """Name the AgentsView timeout only when it changed what the reader is looking at (TB-39).

    Two ways it can, and they are not the same fact:

    1. IT TRUNCATED THE CORPUS. Sessions were killed mid-export and skipped, so the report
       describes a smaller population than the archive holds. TB-21/TB-33's standing rule is
       that a reader must never be left to attribute to the archive a gap that our own
       ceiling caused -- so the ceiling is named next to what it cost.
    2. IT WAS ABSENT. Under `--agentsview-timeout 0` the run was unbounded and could have
       blocked forever (TB-32, deliberately re-armed). No skip can ever record this -- an
       unbounded call does not time out -- so keying disclosure on skips alone would leave
       the ONE configuration that can hang as the only one the report never mentions. A
       clean report is not evidence of a healthy daemon; it may only be evidence of luck.

    `None` means agentsview was never called (raw scan, freeze replay): no fact to state.
    A clean bounded run also says nothing -- a knob sitting at its default is not news.
    """
    if timeout is None:
        return None
    timed_out = sum(1 for s in skips if s.reason is SkipReason.EXPORT_TIMEOUT)
    if timed_out:
        ceiling = "unbounded" if timeout == 0 else f"{timeout}s"
        return (
            f"- AgentsView timeout: {ceiling} — {timed_out} session(s) skipped as "
            f"`export_timeout`; the corpus is truncated by this ceiling, not by the archive."
        )
    if timeout == 0:
        return (
            "- AgentsView timeout: unbounded (--agentsview-timeout 0) — a hung daemon would "
            "have blocked this run indefinitely rather than degrading to raw."
        )
    return None


def _render_agent_breakdown(
    reducer: Reducer,
    census: AgentCensus,
    skips: list[SkipRecord],
    limit: int | None,
    limit_truncated: bool | None,
    sampled_by_agent: dict[str, int] | None,
    frozen_census_note: str | None,
) -> list[str]:
    """The Agent Breakdown table, sampling notes, and any frozen-census caveat."""
    out: list[str] = []
    out.append("## Agent Breakdown")
    out.append("")
    out.append(
        "| agent | sampled | sessions | calls | output_tokens | input_tokens | errors | no_result |"
    )
    out.append("|---|---|---|---|---|---|---|---|")
    cache_caveats: list[str] = []
    # Union, not `reducer.agents`: an agent the window never reached has no AgentStats at
    # all, and dropping its row is the headline bug (TB-33).
    for agent in sorted(set(reducer.agents) | set(census.totals)):
        s = reducer.agents.get(agent, AgentStats())
        sampled = _sampled_cell(
            s.sessions, census.totals.get(agent), census.unavailable_reason is not None
        )
        out.append(
            f"| {agent} | {sampled} | {s.sessions} | {s.calls} | {s.output_tokens} | "
            f"{s.input_tokens} | {s.errors} | {s.no_result} |"
        )
        if s.sessions_with_cache_data > 0:
            # S32: session-grain only, orthogonal to the per-call `cache_assisted`
            # column below -- never mixed into that column, never a sixth section.
            cache_caveats.append(
                f"- {agent}: {s.sessions_with_cache_hit} of {s.sessions_with_cache_data} "
                "sessions carry session-grain `cache_read_tokens` > 0 "
                "(S32: session grain only — not attributable to individual tool calls)."
            )
    out.extend(cache_caveats)
    out.extend(
        _sampling_notes(reducer, census, skips, limit, limit_truncated, sampled_by_agent)
    )
    if frozen_census_note is not None:
        # TB-37: a v2 freeze replay's fractions are real but HISTORICAL (archive size as
        # of freeze time, not today). Rendered right beside the fractions it qualifies --
        # same placement rationale as `_sampling_notes` itself (a reader comparing two
        # rows never scrolls to the Summary) -- so it can never read as "current".
        out.append(frozen_census_note)
    out.append("")
    return out


def _render_tool_leaderboard(reducer: Reducer) -> list[str]:
    """The Tool Leaderboard table and its cache-availability legend."""
    out: list[str] = []
    out.append("## Tool Leaderboard")
    out.append("")
    out.append("| agent | tool | calls | context_tokens | input_tokens | errors | cache_assisted |")
    out.append("|---|---|---|---|---|---|---|")
    ranked = sorted(reducer.tools.items(), key=lambda kv: kv[1].output_tokens, reverse=True)
    for (agent, tool), stats in ranked:
        if stats.cache_hits > 0:
            cache_note = "yes"  # a hit was observed; blindness elsewhere is irrelevant
        elif stats.usage_missing == 0:
            cache_note = "no"  # measured, and it was zero
        elif stats.usage_missing == stats.calls:
            cache_note = "n/a"  # never measurable
        else:
            cache_note = "n/a*"  # partially measurable; some rows blind
        out.append(
            f"| {agent} | {tool} | {stats.calls} | {stats.output_tokens} | "
            f"{stats.input_tokens} | {stats.errors} | {cache_note} |"
        )
    out.append("")
    out.append(
        "`n/a` = usage channel unavailable for every call (S29); "
        "`n/a*` = unavailable for some. Neither is a measured zero. "
        "Per S19 this flag is caveat-only and never affects ranking."
    )
    out.append("")
    return out


def _render_model_breakdown(reducer: Reducer) -> list[str]:
    """The per-model tool breakdown table."""
    out: list[str] = []
    out.append("## Model Breakdown")
    out.append("")
    out.append("| agent | model | tool | calls | context_tokens | input_tokens | errors |")
    out.append("|---|---|---|---|---|---|---|")
    # Descending by context tokens; key breaks ties so the table is deterministic.
    ranked_by_model = sorted(
        reducer.tools_by_model.items(), key=lambda kv: (-kv[1].output_tokens, kv[0])
    )
    for (agent, model, tool), stats in ranked_by_model:
        out.append(
            f"| {agent} | {model} | {tool} | {stats.calls} | {stats.output_tokens} | "
            f"{stats.input_tokens} | {stats.errors} |"
        )
    out.append("")
    return out


def _render_inefficiency_callouts(reducer: Reducer) -> list[str]:
    """The Inefficiency Callouts block (ToolSearch tax, failures, oversized, churn)."""
    out: list[str] = []
    out.append("## Inefficiency Callouts")
    out.append("")
    ineff = reducer.inefficiency
    total = reducer.calls_joined
    share = (ineff.tool_search_calls / total * 100) if total else 0.0
    out.append(
        f"- ToolSearch/deferral tax: {ineff.tool_search_calls} of {total} calls "
        f"({share:.1f}%), {ineff.tool_search_tokens} tokens"
    )
    out.append(_callout("Failures", ineff.failures, total, ineff.failures_by_tool))
    out.append(
        _callout(
            f"Oversized outputs (>= {OVERSIZED_OUTPUT_TOKENS} tokens)",
            ineff.oversized_outputs,
            total,
            ineff.oversized_by_tool,
        )
    )
    out.append(
        _callout("Subagent fan-out calls", ineff.subagent_fanout, total, ineff.subagent_by_tool)
    )
    out.append(
        _callout(
            "Churn (consecutive-repeat retries)", ineff.churn_retries, total, ineff.churn_by_tool
        )
    )
    out.append("")
    return out


def _summary_sampling_lines(
    reducer: Reducer,
    census: AgentCensus,
    skips: list[SkipRecord],
) -> list[str]:
    """Per-agent `scanned of archive` recap, split the same way the sampling notes split.

    The Summary was still making the claim they stopped making (roborev #98/#101).
    `scanned == 0` has two stories, and keying the tail on the zero alone told only one of
    them -- so a report could say "reached, but every session was skipped" beside the table
    and "not reached by this window" in the Summary, about the same agent. A reader who
    scrolls believes the second. One report, one story: an agent with skips WAS reached
    (TB-33 Finding 2).
    """
    if census.unavailable_reason is not None or not census.totals:
        return []
    out = ["- Sampling (scanned of each agent's own archive):"]
    summary_skips = Counter(s.agent for s in skips)
    for agent in sorted(census.totals):
        agent_total = census.totals[agent]
        scanned_agent = reducer.agents.get(agent, AgentStats()).sessions
        pct = f"{scanned_agent / agent_total * 100:.1f}%" if agent_total else "n/a"
        if scanned_agent == 0 and summary_skips[agent]:
            tail = f" — reached, but all {summary_skips[agent]} sampled sessions were skipped"
        elif scanned_agent == 0:
            tail = " — not reached by this window"
        else:
            tail = ""
        out.append(f"  - {agent}: {scanned_agent} of {agent_total} ({pct}){tail}")
    return out


def _summary_run_lines(reducer: Reducer, run_tickets: int | None) -> list[str]:
    """S40 per-run cache cost, plus the three lines that keep its total honest.

    Caveat only -- never ranked, never folded into an inefficiency ratio (S19). Read and
    creation always together (S39).
    """
    if reducer.run is None:
        return []
    run_stats = reducer.run_stats
    out = [
        f"- Run cache tokens (run {reducer.run.run}): "
        f"read={run_stats.read} creation={run_stats.creation} "
        f"({run_stats.candidate_sessions} candidate session"
        f"{'' if run_stats.candidate_sessions == 1 else 's'}; S40 caveat, not ranked)"
    ]
    tickets = run_tickets if run_tickets is not None else reducer.run.ticket_count
    if tickets > 0:
        norm = run_stats.per_ticket(tickets)
        out.append(
            f"  - per ticket ({tickets}): "
            f"read={norm['cache_read']:.1f} creation={norm['cache_creation']:.1f}"
        )
    out.extend(_summary_worktree_claim_line(run_stats))
    if run_stats.unattributed_read or run_stats.unattributed_creation:
        # Straddle spillover: same-session work on branches outside the run. A
        # large value means the run total is a narrow slice of what was spent.
        out.append(
            f"  - unattributed: read={run_stats.unattributed_read} "
            f"creation={run_stats.unattributed_creation} "
            f"(same-session work off the run's branches)"
        )
    if run_stats.detached_sessions:
        # TB-28: usage from DETACHED checkouts (gitBranch="HEAD"). Unattributable
        # by construction -- "HEAD" matches no manifest branch -- so it is neither
        # counted in the run nor discardable: a detached delegator and unrelated
        # detached work look identical. Name it so the run total is never read as
        # complete when it may not be (S23/S38).
        # input/output are shown HERE though the run headline is cache-only (S40):
        # an uncached detached turn has zero cache and real input/output, and a
        # bare "read=0 creation=0" would read as "nothing to see" -- a lie by
        # omission on the one line whose whole job is to disclose what was missed.
        out.append(
            f"  - detached-HEAD (unattributable): "
            f"read={run_stats.detached_read} "
            f"creation={run_stats.detached_creation} "
            f"input={run_stats.detached_input} "
            f"output={run_stats.detached_output} "
            f"({run_stats.detached_sessions} session"
            f"{'' if run_stats.detached_sessions == 1 else 's'}; "
            f"may include run delegators -- run total may be low)"
        )
    missing = run_stats.missing_branches(reducer.run)
    if missing:
        out.append(f"  - matched no entries: {', '.join(missing)}")
    return out + _summary_missing_worktree_line(run_stats, reducer.run)


def _summary_worktree_claim_line(run_stats: RunStats) -> list[str]:
    """Detached entries claimed by a manifest worktree (entry cwd inside it). Part of
    the run headline, shown apart so a reader can see how much of the total rests on
    a dispatch-time directory rather than a branch name."""
    if not run_stats.worktree_sessions:
        return []
    return [
        f"  - via worktree cwd (detached HEAD): read={run_stats.worktree_read} "
        f"creation={run_stats.worktree_creation} "
        f"({run_stats.worktree_sessions} session"
        f"{'' if run_stats.worktree_sessions == 1 else 's'}; included above)"
    ]


def _summary_missing_worktree_line(run_stats: RunStats, run: RunManifest) -> list[str]:
    """A listed worktree no detached entry ran in -- named like an unmatched branch."""
    missing = run_stats.missing_worktrees(run)
    if not missing:
        return []
    return [f"  - worktrees matched no detached entries: {', '.join(missing)}"]


def _summary_join_lines(reducer: Reducer) -> list[str]:
    """Join accounting, plus the S39 session-grain cache caveat when anything measured it."""
    out = [
        f"- Tool calls joined: {reducer.calls_joined}",
        f"- Malformed lines: {reducer.malformed_total}",
    ]
    cache_read_total = sum(s.cache_read_tokens_total for s in reducer.agents.values())
    cache_creation_total = sum(s.cache_creation_tokens_total for s in reducer.agents.values())
    measured_cache_sessions = sum(s.sessions_with_cache_data for s in reducer.agents.values())
    if measured_cache_sessions > 0:
        # S39: read + creation together — a prefix-sharing change trades one for the
        # other, so a read delta alone misleads. Caveat only; never ranks.
        out.append(
            f"- Session-grain cache tokens: read={cache_read_total} "
            f"creation={cache_creation_total} "
            f"({measured_cache_sessions} measured sessions; S39 caveat, not ranked)"
        )
    if reducer.has_claude_usage:
        out.append(
            "- **Usage accounting (S43)** — Claude session and run totals count usage "
            "once per `requestId` within each session, falling back to `message.id`. "
            "Entries without either ID count separately. If a report lacks this note, "
            "check the revision that generated it before comparing totals."
        )
    return out


def _summary_unjoinable_lines(reducer: Reducer) -> list[str]:
    """Records a parser saw but structurally could not join (TB-24).

    Named here so codex's ~4% web-search undercount is never a silent zero. Attributed by
    agent/kind (TB-23's typed-bucket ethos), sorted for a stable diff. Absent entirely when
    there is nothing to report.
    """
    if not reducer.unjoinable:
        return []
    unjoinable_total = sum(reducer.unjoinable.values())
    out = [f"- Unjoinable tool records (seen, not joined): {unjoinable_total}"]
    for (agent_name, kind), count in sorted(reducer.unjoinable.items()):
        out.append(f"  - {agent_name}/{kind}: {count}")
    return out


def _render_summary(
    reducer: Reducer,
    *,
    index_source: str,
    fallback_reason: str | None,
    skips: list[SkipRecord],
    include_subagents: bool,
    subagents_found: int,
    sessions_discovered: int,
    since_note: str | None,
    census: AgentCensus,
    fingerprint: CorpusFingerprint | None,
    freeze_note: str | None,
    run_tickets: int | None,
    agentsview_timeout: float | None,
    raw_root_note: str | None = None,
    restamp_note: str | None = None,
) -> list[str]:
    """The Summary section: provenance, sampling recap, cache/run tokens, and flags."""
    out: list[str] = []
    out.append("## Summary")
    out.append("")
    out.append(f"- Index source: {index_source}")
    if raw_root_note is not None:
        # Beside the index source because it answers the same question -- WHERE the
        # sessions came from. Scanning the wrong root is otherwise indistinguishable
        # from a quiet archive: the numbers render just as confidently either way.
        out.append(f"- {raw_root_note}")
    # Reconcile discovery so `scanned` is never mistaken for the corpus size: a
    # discovered session either scanned or skipped, and every skip is one SkipRecord
    # (TB-21). `discovered` is derived, not a separate count that could drift.
    scanned = reducer.sessions_scanned
    skipped = len(skips)
    out.append(
        f"- Sessions discovered: {scanned + skipped} / scanned: {scanned} / skipped: {skipped}"
    )
    out.extend(_summary_sampling_lines(reducer, census, skips))
    if fingerprint is not None:
        # Identity of the set that produced the numbers above: two reports whose
        # fingerprints match are diffable; a delta between them is code, not the
        # corpus moving underneath (TB-22, S36).
        out.append(
            f"- Corpus fingerprint: {fingerprint.digest} ({fingerprint.count} sessions scanned)"
        )
    if freeze_note is not None:
        out.append(f"- {freeze_note}")
    if skips:
        # Keyed on the typed SkipReason (S34), not a substring scan of prose. A dead
        # index entry (missing_source) and a parser gap (unknown_schema) are counted
        # in separate buckets so the actionable one is never buried under the rest.
        out.append("- Skipped by reason:")
        for reason, count in _reasons_by_count(skips):
            out.append(f"  - {reason.value}: {count}")
    out.extend(_summary_join_lines(reducer))
    out.extend(_summary_run_lines(reducer, run_tickets))
    out.extend(_summary_unjoinable_lines(reducer))
    # Earned, not asserted (TB-31). This line used to render straight from the CLI flag,
    # so it printed "Subagents included: no" on the AgentsView path -- which never listed
    # a subagent and therefore could not have excluded one. Reporting the count actually
    # stamped at discovery means the claim is falsifiable: a `no` beside `0 of N` says
    # the index found no subagents, not that the filter did its job.
    subagent_note = f"{subagents_found} of {sessions_discovered} discovered"
    if include_subagents:
        out.append(f"- Subagents included: yes ({subagent_note} are subagent sessions)")
    else:
        out.append(f"- Subagents included: no ({subagent_note} excluded)")
    if restamp_note is not None:
        # Directly under the count it qualifies: a saved report must not show an
        # `--exclude-subagents` number resting on stale flags with no trace of it.
        out.append(f"- {restamp_note}")
    out.append(f"- AgentsView fallback reason: {fallback_reason if fallback_reason else 'none'}")
    timeout_note = _agentsview_timeout_note(agentsview_timeout, skips)
    if timeout_note:
        out.append(timeout_note)
    out.append("- Note: --since is file-mtime based.")
    if since_note:
        out.append(f"- --since value used: {since_note}")
    return out


def _render_skipped_detail(verbose: bool, skips: list[SkipRecord]) -> list[str]:
    """The verbose-only per-session skip detail (empty unless verbose and skips)."""
    out: list[str] = []
    if verbose and skips:
        # Individual ids live here, never in the default report -- 1600 ids on one
        # line is what made the pre-TB-21 report impossible to tally (TB-21).
        out.append("")
        out.append("### Skipped sessions (detail)")
        out.append("")
        for skip in skips:
            ident = skip.session_id or "(root)"
            out.append(f"- {ident} [{skip.agent}] {skip.reason.value}: {skip.detail}")
    return out


def render_report(
    reducer: Reducer,
    *,
    index_source: str,
    fallback_reason: str | None,
    skips: list[SkipRecord],
    include_subagents: bool,
    subagents_found: int,
    sessions_discovered: int,
    since_note: str | None,
    census: AgentCensus,
    verbose: bool = False,
    fingerprint: CorpusFingerprint | None = None,
    freeze_note: str | None = None,
    frozen_census_note: str | None = None,
    run_tickets: int | None = None,
    limit: int | None = None,
    limit_truncated: bool | None = False,
    sampled_by_agent: dict[str, int] | None = None,
    agentsview_timeout: float | None = None,
    raw_root_note: str | None = None,
    restamp_note: str | None = None,
) -> str:
    """Render the five-section report (S14) with provenance (S15).

    `sampled_by_agent` counts the refs this run actually pulled, per agent, taken AFTER
    `filter_subagents` so it describes the same population the census's `includes` do
    (TB-33 Finding 1). It is what lets the uneven-sampling note apportion a spread between
    truncation and attrition (TB-35); `None` means the caller did not record it, and the
    apportionment is then withheld rather than reconstructed.

    `frozen_census_note` (TB-37) is set by the caller only for a `--freeze` replay whose
    manifest carried a real (v2) census -- the disclosure that the fractions above are
    historical, not live. `render_report` does not derive this itself; it only renders
    what `passive.py` hands it, the same division of labor as `freeze_note`.
    `raw_root_note` follows the same division: `passive.py` sets it only when raw
    discovery actually ran, and this function only places it. So does
    `restamp_note`: set only when a freeze replay kept frozen subagent flags it
    could not re-classify.
    """
    lines: list[str] = ["# Tool Usage Report", ""]
    lines += _render_agent_breakdown(
        reducer, census, skips, limit, limit_truncated, sampled_by_agent, frozen_census_note
    )
    lines += _render_tool_leaderboard(reducer)
    lines += _render_model_breakdown(reducer)
    lines += _render_inefficiency_callouts(reducer)
    lines += _render_summary(
        reducer,
        index_source=index_source,
        fallback_reason=fallback_reason,
        skips=skips,
        include_subagents=include_subagents,
        subagents_found=subagents_found,
        sessions_discovered=sessions_discovered,
        since_note=since_note,
        census=census,
        fingerprint=fingerprint,
        freeze_note=freeze_note,
        run_tickets=run_tickets,
        agentsview_timeout=agentsview_timeout,
        raw_root_note=raw_root_note,
        restamp_note=restamp_note,
    )
    lines += _render_skipped_detail(verbose, skips)
    return "\n".join(lines) + "\n"
