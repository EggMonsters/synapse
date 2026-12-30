"""Command-line interface for the millisecond sliding-window counter."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import sys
from typing import NoReturn, TextIO

from .counter import SlidingWindowCounter


class _CliArgumentError(Exception):
    """Internal exception raised when CLI argument parsing fails."""


class _SilentArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that raises `_CliArgumentError` instead of exiting."""

    def error(self, message: str) -> NoReturn:
        raise _CliArgumentError(message)


def _build_parser() -> _SilentArgumentParser:
    parser = _SilentArgumentParser(
        prog="c03_sliding_window",
        description="Count monotonic millisecond timestamps in a sliding window.",
        add_help=False,
    )
    parser.add_argument(
        "--window-ms",
        required=True,
        type=int,
        help="Positive sliding window duration in milliseconds.",
    )
    return parser


def run_cli(
    argv: Sequence[str] | None = None,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Run the sliding-window counter CLI and return a process exit code."""
    in_stream = sys.stdin if stdin is None else stdin
    out_stream = sys.stdout if stdout is None else stdout
    err_stream = sys.stderr if stderr is None else stderr

    parser = _build_parser()
    try:
        args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
        counter = SlidingWindowCounter(args.window_ms)
    except (_CliArgumentError, TypeError, ValueError) as exc:
        err_stream.write(f"error: {exc}\n")
        return 2

    for line_no, raw_line in enumerate(in_stream, start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            ts = int(stripped)
        except ValueError:
            err_stream.write(f"error: line {line_no}: invalid integer timestamp {stripped!r}\n")
            return 2

        try:
            active_count = counter.record(ts)
        except ValueError as exc:
            err_stream.write(f"error: line {line_no}: {exc}\n")
            return 2

        out_stream.write(f"{active_count}\n")

    return 0


def main() -> None:
    """CLI entrypoint invoking `run_cli()` and exiting with its return code."""
    raise SystemExit(run_cli())


if __name__ == "__main__":
    main()
