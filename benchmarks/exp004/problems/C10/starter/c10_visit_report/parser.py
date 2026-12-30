"""Timezone-aware timestamp parser and raw event record validator."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from c10_visit_report.models import VisitEvent


def parse_utc_timestamp(value: Any) -> datetime:
    """Parse an offset-aware ISO-8601 timestamp string and convert it to UTC."""
    raise NotImplementedError("parse_utc_timestamp must be implemented")


def parse_raw_event(raw: Any, default_channel: str | None = None) -> VisitEvent:
    """Validate and normalize a raw visit record into a VisitEvent."""
    raise NotImplementedError("parse_raw_event must be implemented")
