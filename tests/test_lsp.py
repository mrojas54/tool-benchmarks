"""S44: session A/B token comparison (with vs without one tool)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from toolbench import cli, lsp


def _response(
    req: str,
    tool_id: str,
    name: str,
    tool_input: dict[str, object],
    result: str,
    *,
    usage: dict[str, int] | None,
    model: str = "claude-opus-5-5",
    blocks: int = 1,
) -> list[dict[str, object]]:
    """One API response (possibly split over `blocks` entries) plus its tool result."""
    message: dict[str, object] = {"role": "assistant", "model": model}
    if usage is not None:
        message["usage"] = usage
    entries: list[dict[str, object]] = []
    for index in range(blocks):
        content: list[dict[str, object]] = (
            [{"type": "tool_use", "id": tool_id, "name": name, "input": tool_input}]
            if index == blocks - 1
            else [{"type": "text", "text": "looking"}]
        )
        entries.append(
            {
                "type": "assistant",
                "sessionId": "s",
                "timestamp": "2026-12-12T09:00:00Z",
                "requestId": req,
                "message": {**message, "content": content},
            }
        )
    entries.append(
        {
            "type": "user",
            "sessionId": "s",
            "timestamp": "2026-12-12T09:00:01Z",
            "toolUseID": tool_id,
            "toolUseResult": result,
            "message": {"role": "user", "content": "result"},
        }
    )
    return entries


def _usage(inp: int, create: int, read: int, out: int) -> dict[str, int]:
    return {
        "input_tokens": inp,
        "cache_creation_input_tokens": create,
        "cache_read_input_tokens": read,
        "output_tokens": out,
    }


def _write(path: Path, entries: list[dict[str, object]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
    return path


def _with_session(path: Path) -> Path:
    lsp_input = {"operation": "findReferences", "filePath": "store.go", "line": 18, "character": 6}
    return _write(
        path,
        _response("r1", "t1", "LSP", lsp_input, "x" * 400,
                  usage=_usage(10, 1000, 5000, 50), blocks=2)
        + _response("r2", "t2", "Read", {"file_path": "store.go"}, "y" * 800,
                    usage=_usage(5, 200, 6000, 40)),
    )


def _without_session(path: Path) -> Path:
    return _write(
        path,
        _response("r1", "t1", "Bash", {"command": "rg -n 'analytics.Open' ."}, "z" * 4000,
                  usage=_usage(10, 3000, 5000, 80))
        + _response("r2", "t2", "Bash", {"command": "rg -n 'Store struct'"}, "z" * 2000,
                    usage=_usage(5, 1500, 8000, 60))
        + _response("r3", "t3", "Read", {"file_path": "store.go"}, "y" * 800,
                    usage=_usage(5, 200, 9000, 40)),
    )


TOOLS = frozenset({"LSP"})


def test_arm_sums_usage_once_per_response_and_counts_calls(tmp_path: Path) -> None:
    arm = lsp.measure_arm("with", [_with_session(tmp_path / "w.jsonl")], TOOLS)
    # r1 is split over two entries repeating one usage: charged once (S43).
    assert arm.responses == 2
    assert (arm.input_tokens, arm.cache_creation_tokens) == (15, 1200)
    assert (arm.cache_read_tokens, arm.output_tokens) == (11000, 90)
    assert arm.total_tokens == 15 + 1200 + 11000 + 90
    assert (arm.tool_calls, arm.focus_calls, arm.bash_calls) == (2, 1, 0)
    assert arm.result_tokens == (400 + 800) // 4
    assert arm.models == {"claude-opus-5-5"}


def test_subagent_transcripts_are_folded_in_unless_excluded(tmp_path: Path) -> None:
    session = _with_session(tmp_path / "abc.jsonl")
    _without_session(tmp_path / "abc" / "subagents" / "agent-1.jsonl")
    folded = lsp.measure_arm("with", [session], TOOLS)
    bare = lsp.measure_arm("with", [session], TOOLS, include_subagents=False)
    assert folded.subagent_files == 1 and bare.subagent_files == 0
    assert folded.responses == bare.responses + 3
    assert folded.bash_calls == 2


def test_report_shows_per_session_means_and_signed_delta(tmp_path: Path) -> None:
    w = lsp.measure_arm("with", [_with_session(tmp_path / "w.jsonl")], TOOLS)
    wo = lsp.measure_arm("without", [_without_session(tmp_path / "wo.jsonl")], TOOLS)
    lsp.check_arms(w, wo, "LSP")
    report = lsp.render_report(w, wo, ["LSP"])
    assert "| with (n=1) | without (n=1) |" in report
    # with total 12,305; without total 26,900 -> -14,595, -54.3%.
    assert "| 12,305 | 26,900 | -14,595 | -54.3% |" in report
    assert "| `LSP` calls | 1 | 0 | +1 | — |" in report
    assert "shows a direction, not a confirmed saving" in report
    assert "Models differ" not in report


def test_means_divide_by_session_count(tmp_path: Path) -> None:
    sessions = [_with_session(tmp_path / f"w{i}.jsonl") for i in range(3)]
    w = lsp.measure_arm("with", sessions, TOOLS)
    wo_sessions = [_without_session(tmp_path / f"wo{i}.jsonl") for i in range(3)]
    wo = lsp.measure_arm("without", wo_sessions, TOOLS)
    report = lsp.render_report(w, wo, ["LSP"])
    assert "| 12,305 | 26,900 | -14,595 | -54.3% |" in report
    assert "not a confirmed saving" not in report


def test_model_mismatch_is_named(tmp_path: Path) -> None:
    w = lsp.measure_arm("with", [_with_session(tmp_path / "w.jsonl")], TOOLS)
    other = _write(
        tmp_path / "wo.jsonl",
        _response("r1", "t1", "Bash", {"command": "rg x"}, "z", usage=_usage(1, 1, 1, 1),
                  model="claude-sonnet-5-5"),
    )
    wo = lsp.measure_arm("without", [other], TOOLS)
    assert "Models differ between arms" in lsp.render_report(w, wo, ["LSP"])


def test_with_arm_that_never_called_the_tool_is_refused(tmp_path: Path) -> None:
    w = lsp.measure_arm("with", [_without_session(tmp_path / "w.jsonl")], TOOLS)
    wo = lsp.measure_arm("without", [_without_session(tmp_path / "wo.jsonl")], TOOLS)
    with pytest.raises(lsp.LspRefused, match="never called LSP"):
        lsp.check_arms(w, wo, "LSP")


def test_without_arm_that_called_the_tool_is_refused(tmp_path: Path) -> None:
    w = lsp.measure_arm("with", [_with_session(tmp_path / "w.jsonl")], TOOLS)
    wo = lsp.measure_arm("without", [_with_session(tmp_path / "wo.jsonl")], TOOLS)
    with pytest.raises(lsp.LspRefused, match="'without' arm called LSP 1 time"):
        lsp.check_arms(w, wo, "LSP")


def test_empty_arm_is_refused(tmp_path: Path) -> None:
    w = lsp.measure_arm("with", [_with_session(tmp_path / "w.jsonl")], TOOLS)
    wo = lsp.measure_arm("without", [], TOOLS)
    with pytest.raises(lsp.LspRefused, match="'without' arm has no sessions"):
        lsp.check_arms(w, wo, "LSP")


def test_unmeasured_session_is_refused_not_counted_as_zero(tmp_path: Path) -> None:
    path = _write(
        tmp_path / "w.jsonl",
        _response("r1", "t1", "LSP", {"operation": "hover"}, "x", usage=None),
    )
    with pytest.raises(lsp.LspRefused, match="unmeasured"):
        lsp.measure_arm("with", [path], TOOLS)


def test_missing_and_non_claude_files_are_refused(tmp_path: Path) -> None:
    with pytest.raises(lsp.LspRefused, match="no such session file"):
        lsp.measure_arm("with", [tmp_path / "nope.jsonl"], TOOLS)
    codex = Path(__file__).parent / "fixtures" / "schema_codex.jsonl"
    with pytest.raises(lsp.LspRefused, match="not a native Claude Code transcript"):
        lsp.measure_arm("with", [codex], TOOLS)


def test_cli_writes_report_and_refusal_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    w = _with_session(tmp_path / "w.jsonl")
    wo = _without_session(tmp_path / "wo.jsonl")
    out = tmp_path / "reports" / "lsp.md"
    assert cli.main(["lsp", "--with", str(w), "--without", str(wo), "--out", str(out)]) == 0
    assert "LSP token comparison (S44)" in out.read_text(encoding="utf-8")

    refused = tmp_path / "refused.md"
    code = cli.main(["lsp", "--with", str(wo), "--without", str(wo), "--out", str(refused)])
    assert code == 1
    assert not refused.exists()
    assert "refused" in capsys.readouterr().err


def test_cli_tool_flag_overrides_default(tmp_path: Path) -> None:
    w = _write(
        tmp_path / "w.jsonl",
        _response("r1", "t1", "mcp__gopls__references", {"symbol": "Store"}, "x" * 40,
                  usage=_usage(1, 1, 1, 1)),
    )
    wo = _without_session(tmp_path / "wo.jsonl")
    out = tmp_path / "lsp.md"
    code = lsp.main(["--with", str(w), "--without", str(wo),
                    "--tool", "mcp__gopls__references", "--out", str(out)])
    assert code == 0
    assert "`mcp__gopls__references` calls | 1 | 0" in out.read_text(encoding="utf-8")
