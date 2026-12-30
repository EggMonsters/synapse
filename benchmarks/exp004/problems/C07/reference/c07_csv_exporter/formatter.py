"""In-memory CSV formatter."""

from __future__ import annotations

import csv
import io
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from c07_csv_exporter.schema import ExportSchema


def render_csv(headers: Sequence[str], rows: Iterable[Mapping[str, Any]]) -> str:
    """Render headers and rows into an RFC-4180 CSV string with '\\n' line endings."""
    schema = ExportSchema(tuple(headers) if not isinstance(headers, (str, bytes, bytearray)) else headers)  # type: ignore[arg-type]
    normalized_rows = [schema.normalize(row) for row in rows]

    buf = io.StringIO(newline="")
    writer = csv.writer(
        buf,
        delimiter=",",
        quotechar='"',
        doublequote=True,
        quoting=csv.QUOTE_MINIMAL,
        lineterminator="\n",
    )
    writer.writerow(schema.headers)
    writer.writerows(normalized_rows)
    return buf.getvalue()
