"""Schema validation and row normalization for CSV export."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any


class ExportError(ValueError):
    """Raised when CSV export headers or row payloads violate the schema."""


def validate_headers(headers: Sequence[str]) -> tuple[str, ...]:
    """Validate column headers and return them as a tuple."""
    if isinstance(headers, (str, bytes, bytearray)) or not isinstance(headers, Sequence):
        raise ExportError("headers must be a sequence of column names")
    if len(headers) == 0:
        raise ExportError("headers must not be empty")

    validated: list[str] = []
    seen: set[str] = set()
    for col in headers:
        if not isinstance(col, str):
            raise ExportError(f"header name must be str, got {type(col).__name__}")
        if not col.strip():
            raise ExportError("header name must not be empty or whitespace")
        if col in seen:
            raise ExportError(f"duplicate header name: {col!r}")
        seen.add(col)
        validated.append(col)
    return tuple(validated)


def normalize_row(row: Mapping[str, Any], headers: Sequence[str]) -> list[str]:
    """Normalize a single row mapping into ordered CSV field strings."""
    cols = validate_headers(headers)
    return _normalize_row_with_validated_headers(row, cols, set(cols))


def _normalize_row_with_validated_headers(
    row: Mapping[str, Any],
    cols: tuple[str, ...],
    allowed: set[str],
) -> list[str]:
    if not isinstance(row, Mapping):
        raise ExportError(f"row must be a mapping, got {type(row).__name__}")

    extra_keys = [key for key in row.keys() if key not in allowed]
    if extra_keys:
        extra_str = ", ".join(repr(k) for k in sorted(extra_keys, key=str))
        raise ExportError(f"unexpected extra field(s): {extra_str}")

    result: list[str] = []
    for col in cols:
        if col not in row:
            result.append("")
        else:
            val = row[col]
            result.append("" if val is None else str(val))
    return result


@dataclass(frozen=True)
class ExportSchema:
    """Validated column header schema."""

    headers: tuple[str, ...]

    def __post_init__(self) -> None:
        validated = validate_headers(self.headers)
        object.__setattr__(self, "headers", validated)

    def normalize(self, row: Mapping[str, Any]) -> list[str]:
        """Validate and align a mapping row to this schema's header order."""
        return _normalize_row_with_validated_headers(row, self.headers, set(self.headers))
