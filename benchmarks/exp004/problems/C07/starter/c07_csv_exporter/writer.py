"""Atomic UTF-8 CSV file writer."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class ExportResult:
    """Metadata returned after a successful CSV file export."""

    path: Path
    row_count: int
    columns: tuple[str, ...]


def export_csv(
    output_path: str | Path,
    headers: Sequence[str],
    rows: Iterable[Mapping[str, Any]],
) -> ExportResult:
    """Validate, render, and atomically write CSV data as UTF-8 to output_path."""
    raise NotImplementedError("export_csv must be implemented")
