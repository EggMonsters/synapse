"""Schema validation and row normalization for CSV export."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any


class ExportError(ValueError):
    """Raised when CSV export headers or row payloads violate the schema."""


@dataclass(frozen=True)
class ExportSchema:
    """Validated column header schema."""

    headers: tuple[str, ...]

    def normalize(self, row: Mapping[str, Any]) -> list[str]:
        """Validate and align a mapping row to this schema's header order."""
        raise NotImplementedError("ExportSchema.normalize must be implemented")


def validate_headers(headers: Sequence[str]) -> tuple[str, ...]:
    """Validate column headers and return them as a tuple."""
    raise NotImplementedError("validate_headers must be implemented")


def normalize_row(row: Mapping[str, Any], headers: Sequence[str]) -> list[str]:
    """Normalize a single row mapping into ordered CSV field strings."""
    raise NotImplementedError("normalize_row must be implemented")
