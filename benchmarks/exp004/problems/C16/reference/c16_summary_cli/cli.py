"""Command-line entry point for the summary tool."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Sequence, TextIO

from .formatter import summarize_text
from .parser import InputValidationError


class _QuietArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that writes errors to an injected stderr stream."""

    def __init__(self, err_stream: TextIO) -> None:
        super().__init__(prog="summary", add_help=True)
        self._err_stream = err_stream

    def error(self, message: str) -> None:
        self._err_stream.write(f"error: {message}\n")
        raise SystemExit(2)


def _build_parser(err_stream: TextIO) -> argparse.ArgumentParser:
    parser = _QuietArgumentParser(err_stream)
    parser.add_argument(
        "--file",
        dest="file_path",
        default=None,
        help="Path to input UTF-8 file, or '-' for standard input.",
    )
    return parser


def _read_source_text(file_path: str | None, in_stream: TextIO) -> str:
    if file_path is None or file_path == "-":
        return in_stream.read()
    return Path(file_path).read_text(encoding="utf-8")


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

    parser = _build_parser(err_stream)
    try:
        args = parser.parse_args(list(argv) if argv is not None else [])
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    try:
        text = _read_source_text(args.file_path, in_stream)
        rendered = summarize_text(text)
    except (OSError, UnicodeDecodeError, InputValidationError) as exc:
        err_stream.write(f"error: {exc}\n")
        return 2

    out_stream.write(rendered)
    return 0
