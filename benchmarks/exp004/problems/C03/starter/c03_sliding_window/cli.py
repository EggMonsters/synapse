"""Command-line interface for the millisecond sliding-window counter."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TextIO

from .counter import SlidingWindowCounter


def run_cli(
    argv: Sequence[str] | None = None,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Run the sliding-window counter CLI and return a process exit code.

    Accepts `--window-ms <int>` and reads one millisecond timestamp per non-blank
    line from `stdin`, writing the resulting count per line to `stdout`.
    Returns `0` on success, or `2` after writing a diagnostic to `stderr` on error.
    """
    raise NotImplementedError("run_cli is not implemented")


def main() -> None:
    """CLI entrypoint invoking `run_cli()` and exiting with its return code."""
    raise NotImplementedError("main is not implemented")


if __name__ == "__main__":
    main()
