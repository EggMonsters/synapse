"""Command-line entry point for the summary tool."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Sequence, TextIO

from .formatter import build_summary, render_file_summary, render_summary
from .parser import InputValidationError, parse_records


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="summary", add_help=True)
    parser.add_argument(
        "--file",
        dest="file_path",
        default=None,
        help="Path to input UTF-8 file, or '-' for standard input.",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Run the summary CLI and return a process exit code."""
    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout
    err_stream = stderr if stderr is not None else sys.stderr

    parser = _build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else [])
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if args.file_path and args.file_path != "-":
        try:
            text = Path(args.file_path).read_text(encoding="utf-8")
            records = parse_records(text)
            summary = build_summary(records)
            out_stream.write(render_file_summary(summary))
            return 0
        except (OSError, UnicodeDecodeError, InputValidationError) as exc:
            out_stream.write(f"error: {exc}\n")
            return 1

    try:
        text = in_stream.read()
        records = parse_records(text)
        summary = build_summary(records)
        out_stream.write(render_summary(summary) + "\n")
        return 0
    except (OSError, UnicodeDecodeError, InputValidationError) as exc:
        err_stream.write(f"error: {exc}\n")
        return 1
