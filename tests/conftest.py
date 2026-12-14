"""Block raw discovery and replay in the live archive and calls to AgentsView.

Use a temporary root for raw sessions and inject tests.fakes.FakeRunner for AgentsView.
"""

import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from toolbench.sources import DEFAULT_RAW_ROOT, RawFileLoader, SessionRef

_LIVE_ARCHIVE = Path(DEFAULT_RAW_ROOT).expanduser().resolve()


def _check_archive_path(path: Path) -> None:
    if path.resolve().is_relative_to(_LIVE_ARCHIVE):
        raise AssertionError(
            f"test reached the live session archive ({DEFAULT_RAW_ROOT}). "
            "Use a temporary root and freeze only fixture paths."
        )


@pytest.fixture(autouse=True)
def _forbid_live_archive(monkeypatch: pytest.MonkeyPatch) -> None:
    original_expanduser = Path.expanduser
    original_lines = RawFileLoader.lines
    original_run = subprocess.run

    def guarded_expanduser(self: Path) -> Path:
        expanded = original_expanduser(self)
        _check_archive_path(expanded)
        return expanded

    def guarded_lines(self: RawFileLoader, ref: SessionRef) -> Iterator[str]:
        # Frozen paths bypass discovery and arrive here without expansion.
        if ref.path is not None:
            _check_archive_path(Path(ref.path))
        return original_lines(self, ref)

    def guarded_run(args: Any, *rest: Any, **kwargs: Any) -> Any:
        if isinstance(args, (list, tuple)) and args and args[0] == "agentsview":
            raise AssertionError(
                f"test ran the real agentsview ({args[:3]}). Inject tests.fakes.FakeRunner."
            )
        return original_run(args, *rest, **kwargs)

    monkeypatch.setattr(Path, "expanduser", guarded_expanduser)
    monkeypatch.setattr(RawFileLoader, "lines", guarded_lines)
    monkeypatch.setattr(subprocess, "run", guarded_run)
