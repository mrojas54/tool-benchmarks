"""Suite-wide guard: no test may read the operator's live session archive.

On a developer machine the archive is thousands of transcripts and gigabytes, and
growing. A test that reaches it is slow, depends on whoever runs it, and passes in
CI only because CI has neither the archive nor `agentsview` (M2, 20261130
tech-debt report). There are two doors, and both are closed here:

- raw discovery expands `DEFAULT_RAW_ROOT` through `Path.expanduser`;
- the default runner shells out to the real `agentsview`, which reads the archive
  itself. Tests inject a `FakeRunner` instead.
"""

import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from toolbench.sources import DEFAULT_RAW_ROOT

_LIVE_ARCHIVE = Path(DEFAULT_RAW_ROOT).expanduser()
_FIX = "pass root=<tmp dir> and an injected runner (tests.fakes.FakeRunner) instead"


@pytest.fixture(autouse=True)
def _forbid_live_archive(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    original_expanduser = Path.expanduser
    original_run = subprocess.run

    def guarded_expanduser(self: Path) -> Path:
        expanded = original_expanduser(self)
        if expanded == _LIVE_ARCHIVE:
            raise AssertionError(
                f"test reached the live session archive ({DEFAULT_RAW_ROOT}); {_FIX}"
            )
        return expanded

    def guarded_run(args: Any, *rest: Any, **kwargs: Any) -> Any:
        if isinstance(args, (list, tuple)) and args and args[0] == "agentsview":
            raise AssertionError(f"test ran the real agentsview ({args[:3]}); {_FIX}")
        return original_run(args, *rest, **kwargs)

    monkeypatch.setattr(Path, "expanduser", guarded_expanduser)
    monkeypatch.setattr(subprocess, "run", guarded_run)
    yield
