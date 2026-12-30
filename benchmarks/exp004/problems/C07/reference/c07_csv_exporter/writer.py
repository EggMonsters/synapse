"""Atomic UTF-8 CSV file writer."""

from __future__ import annotations

import os
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from c07_csv_exporter.formatter import render_csv
from c07_csv_exporter.schema import validate_headers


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
    cols = validate_headers(headers)
    materialized_rows = list(rows)
    content = render_csv(cols, materialized_rows)

    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)

    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=str(target.parent),
            prefix=".csv_export_",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            handle.write(content)
            handle.flush()
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    return ExportResult(path=target, row_count=len(materialized_rows), columns=cols)
