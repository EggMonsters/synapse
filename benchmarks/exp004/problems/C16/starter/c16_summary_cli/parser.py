"""Record parsing for category,amount lines."""

from __future__ import annotations

from dataclasses import dataclass


class InputValidationError(ValueError):
    """Raised when an input record fails format or range validation."""


@dataclass(frozen=True)
class Record:
    """Single validated expense or quantity record."""

    category: str
    amount: int


def parse_records(text: str) -> list[Record]:
    """Parse newline-delimited category,amount text into records."""
    if not text.strip():
        raise InputValidationError("input contains no records")

    records: list[Record] = []
    for line_no, raw_line in enumerate(text.split("\n"), start=1):
        if raw_line == "":
            continue
        if "," not in raw_line:
            raise InputValidationError(f"line {line_no}: expected 'category,amount'")
        parts = raw_line.split(",", 1)
        category = parts[0].strip()
        raw_amount = parts[1].strip()
        if not category:
            raise InputValidationError(f"line {line_no}: empty category")
        try:
            amount = int(raw_amount)
        except ValueError as exc:
            raise InputValidationError(f"line {line_no}: invalid integer amount") from exc
        if amount < 0:
            raise InputValidationError(f"line {line_no}: amount must be non-negative")
        records.append(Record(category=category, amount=amount))
    return records
