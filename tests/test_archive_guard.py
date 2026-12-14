"""Exercise the test guard against a simulated archive."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from tests.fakes import FakeRunner
from toolbench.freeze import write_manifest
from toolbench.passive import main
from toolbench.sources import SessionRef, iter_session_files


@pytest.fixture
def archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path.resolve() / "projects"
    root.mkdir()
    monkeypatch.setattr("tests.conftest._LIVE_ARCHIVE", root)
    return root


def test_guard_blocks_raw_discovery_below_archive(archive: Path) -> None:
    project = archive / "project"
    project.mkdir()
    with pytest.raises(AssertionError, match="live session archive"):
        main(["--index-source", "raw", "--raw-root", str(project)], runner=FakeRunner([]))


def test_guard_blocks_archive_parent_even_when_limit_selects_only_fixture(archive: Path) -> None:
    root = archive.parent
    # The fixture sorts first. The census still walks both directories before loading it.
    fixture = root / "aaa" / "fixture.jsonl"
    session = archive / "project" / "session.jsonl"
    for path in (fixture, session):
        path.parent.mkdir()
        path.write_text(json.dumps({"sessionId": path.stem}) + "\n", encoding="utf-8")

    args = ["--index-source", "raw", "--raw-root", str(root), "--limit", "1"]
    with pytest.raises(AssertionError, match="live session archive"):
        main(args, runner=FakeRunner([]))


def test_guard_allows_expanding_parent_but_blocks_walk_before_glob(
    archive: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(archive.parent))
    assert Path("~").expanduser() == archive.parent

    with (
        patch.object(Path, "rglob") as walk,
        pytest.raises(AssertionError, match="live session archive"),
    ):
        list(iter_session_files(root="~"))
    walk.assert_not_called()


@pytest.mark.parametrize("via_symlink", [False, True], ids=["absolute", "symlink"])
def test_guard_blocks_frozen_path(archive: Path, tmp_path: Path, via_symlink: bool) -> None:
    transcript = archive / "session.jsonl"
    transcript.write_text('{"sessionId":"session"}\n', encoding="utf-8")
    if via_symlink:
        alias = tmp_path / "alias.jsonl"
        alias.symlink_to(transcript)
        transcript = alias
    manifest = tmp_path / "freeze.json"
    ref = SessionRef("claude-code", "raw", "project", "session", str(transcript))
    write_manifest(str(manifest), [ref], "test")

    with pytest.raises(AssertionError, match="live session archive"):
        main(["--freeze", str(manifest)], root=str(tmp_path), runner=FakeRunner([]))


def test_guard_allows_sibling_with_shared_prefix(archive: Path, tmp_path: Path) -> None:
    root = archive.with_name("projects-copy")
    root.mkdir()
    (root / "session.jsonl").write_text('{"sessionId":"session"}\n', encoding="utf-8")
    report = tmp_path / "report.md"
    args = ["--index-source", "raw", "--raw-root", str(root), "--out", str(report)]

    assert main(args, runner=FakeRunner([])) == 0
    assert "scanned: 1" in report.read_text(encoding="utf-8")
