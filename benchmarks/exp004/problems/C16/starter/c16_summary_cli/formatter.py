"""Summary aggregation and JSON rendering."""

from __future__ import annotations

import json
from typing import Any

from .parser import Record, parse_records


def build_summary(records: list[Record]) -> dict[str, Any]:
    """Aggregate records into totals and per-category sums."""
    totals: dict[str, int] = {}
    total_amount = 0
    for record in records:
        totals[record.category] = totals.get(record.category, 0) + record.amount
        total_amount += record.amount
    return {
        "by_category": dict(sorted(totals.items())),
        "total_amount": total_amount,
        "total_count": len(records),
    }


def render_summary(summary: dict[str, Any]) -> str:
    """Serialize a summary dictionary to JSON text."""
    return json.dumps(summary, sort_keys=True) + "\n"


def render_file_summary(summary: dict[str, Any]) -> str:
    """Serialize a summary dictionary for file output."""
    return json.dumps(summary, sort_keys=True, ensure_ascii=False, indent=2) + "\n\n"


def summarize_text(text: str) -> str:
    """Parse, aggregate, and render input text."""
    records = parse_records(text)
    summary = build_summary(records)
    return render_summary(summary)
