"""Unified `toolbench` console entry point.

`toolbench passive ...`, `toolbench probe ...`, `toolbench lsp ...` and
`toolbench worktrees ...` hand their remaining argv to the sub-CLIs
(`toolbench.passive.main`, `toolbench.probe.main`, `toolbench.lsp.main`,
`toolbench.worktrees.main`) VERBATIM. The dispatcher
parses nothing beyond the subcommand name: the sub-CLIs own their flags,
including `--help`. argparse's REMAINDER is avoided on purpose -- it mishandles
a leading option (python/cpython#61252), which is the shape of every real
invocation (`toolbench passive --agent all`).

Imports are lazy per subcommand: `toolbench.probe` imports `toolbench.complex`,
which loads the DEFECTS fixtures at import time -- a broken fixture must fail
`toolbench probe`, never `toolbench passive`, `toolbench worktrees` or `--help`.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Sequence

_TRACING_ENV_VAR = "TOOLBENCH_TRACING"

_HELP = """\
usage: toolbench <command> [options]

Tool-benchmark harness.

commands:
  passive   Passive tool-usage analyzer (delegates to toolbench.passive).
  probe     Active tool-vs-Bash probe comparison (delegates to toolbench.probe).
  lsp       Token use of a task run with vs without the LSP tool (toolbench.lsp).
  worktrees Linked git worktree inventory with a reclaim verdict per tree.

Run `toolbench <command> --help` for that command's options.
"""


def _run_command(
    command: str,
    operation: Callable[[], int],
    *,
    trace: bool,
) -> int:
    if trace:
        from toolbench.tracing import run_traced

        operation = run_traced(command)(operation)
    return operation()


def _tracing_requested() -> bool:
    """Enable optional tracing only when the operator explicitly requests it."""
    return os.environ.get(_TRACING_ENV_VAR) == "1"


def _operation(command: str, rest: list[str]) -> Callable[[], int] | None:
    """The sub-CLI for `command`, imported lazily; None for an unknown command."""
    if command == "passive":
        from toolbench import passive

        return lambda: passive.main(rest)
    if command == "probe":
        from toolbench import probe

        def run_probe() -> int:
            probe.main(rest)  # returns None; success is "did not raise"
            return 0

        return run_probe
    if command == "lsp":
        from toolbench import lsp

        return lambda: lsp.main(rest)
    if command == "worktrees":
        from toolbench import worktrees

        return lambda: worktrees.main(rest)
    return None


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print(_HELP, file=sys.stderr, end="")
        return 2
    if args[0] in ("-h", "--help"):
        print(_HELP, end="")
        return 0
    command, rest = args[0], args[1:]
    operation = _operation(command, rest)
    if operation is None:
        print(f"toolbench: unknown command {command!r}\n\n{_HELP}", file=sys.stderr, end="")
        return 2
    # The worktrees SessionStart hook must stay silent and fast: never traced.
    hook = command == "worktrees" and "--hook" in rest
    trace = argv is None and _tracing_requested() and not hook
    return _run_command(command, operation, trace=trace)


if __name__ == "__main__":
    raise SystemExit(main())
