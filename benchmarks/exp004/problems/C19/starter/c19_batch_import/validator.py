"""Line validation for record_id,category,amount inputs."""

from __future__ import annotations

from dataclasses import dataclass

from .reader import RawLine


@dataclass(frozen=True)
class ValidRecord:
    """Validated record ready to be committed."""

    line_no: int
    record_id: str
    category: str
    amount: int


@dataclass(frozen=True)
class InvalidLine:
    """Rejected source line with its failure reason."""

    line_no: int
    raw_text: str
    reason: str


class RecordValidator:
    """Parses and validates raw lines into ValidRecord or InvalidLine."""

    def validate_line(self, raw: RawLine) -> ValidRecord | InvalidLine:
        """Validate a single raw line."""
        stripped = raw.text.strip()
        if not stripped:
            return InvalidLine(line_no=raw.line_no, raw_text=raw.text, reason="empty line")

        parts = stripped.split(",")
        if len(parts) != 3:
            return InvalidLine(
                line_no=raw.line_no,
                raw_text=raw.text,
                reason="expected 3 comma-separated fields",
            )

        record_id = parts[0].strip()
        category = parts[1].strip()
        raw_amount = parts[2].strip()

        if not record_id:
            return InvalidLine(line_no=raw.line_no, raw_text=raw.text, reason="empty record_id")
        if not category:
            return InvalidLine(line_no=raw.line_no, raw_text=raw.text, reason="empty category")

        try:
            amount = int(raw_amount)
        except ValueError:
            return InvalidLine(line_no=raw.line_no, raw_text=raw.text, reason="invalid integer amount")

        if amount < 0:
            return InvalidLine(line_no=raw.line_no, raw_text=raw.text, reason="negative amount")

        return ValidRecord(
            line_no=raw.line_no,
            record_id=record_id,
            category=category,
            amount=amount,
        )

    def validate_batch(
        self, lines: list[RawLine]
    ) -> tuple[list[ValidRecord], list[InvalidLine]]:
        """Validate all lines in a batch, preserving original order."""
        valid: list[ValidRecord] = []
        invalid: list[InvalidLine] = []
        for raw in lines:
            result = self.validate_line(raw)
            if isinstance(result, ValidRecord):
                valid.append(result)
            else:
                invalid.append(result)
        return valid, invalid
