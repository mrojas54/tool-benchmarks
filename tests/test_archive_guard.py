"""Exercise the test guard against a simulated archive."""

from pathlib import Path

import pytest

from tests.fakes import FakeRunner
from toolbench.freeze import write_manifest
from toolbench.passive import main
from toolbench.sources import SessionRef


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


def test_guard_blocks_frozen_absolute_path(archive: Path, tmp_path: Path) -> None:
    transcript = archive / "session.jsonl"
    transcript.write_text('{"sessionId":"session"}\n', encoding="utf-8")
    manifest = tmp_path / "freeze.json"
    ref = SessionRef("claude-code", "raw", "project", "session", str(transcript))
    write_manifest(str(manifest), [ref], "test")

    with pytest.raises(AssertionError, match="live session archive"):
        main(["--freeze", str(manifest)], root=str(tmp_path), runner=FakeRunner([]))
