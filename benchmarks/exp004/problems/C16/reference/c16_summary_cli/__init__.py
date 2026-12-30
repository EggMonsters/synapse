"""Summary CLI package."""

from .cli import main
from .formatter import build_summary, render_summary, summarize_text
from .parser import InputValidationError, Record, parse_records

__all__ = [
    "InputValidationError",
    "Record",
    "build_summary",
    "main",
    "parse_records",
    "render_summary",
    "summarize_text",
]
