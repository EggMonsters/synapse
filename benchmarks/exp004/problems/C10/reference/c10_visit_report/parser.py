"""Timezone-aware timestamp parser and raw event record validator."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from c10_visit_report.models import VisitEvent


def _require_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a non-empty string")
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{field_name} must be a non-empty string")
    return normalized


def parse_utc_timestamp(value: Any) -> datetime:
    """Parse an offset-aware ISO-8601 timestamp string and convert it to UTC."""
    text = _require_non_empty_str(value, "timestamp")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"invalid ISO-8601 timestamp: {text!r}") from exc

    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"timestamp must include a timezone offset: {text!r}")

    return dt.astimezone(timezone.utc)


def parse_raw_event(raw: Any, default_channel: str | None = None) -> VisitEvent:
    """Validate and normalize a raw visit record into a VisitEvent."""
    if not isinstance(raw, Mapping):
        raise ValueError("raw event must be a mapping")

    event_id = _require_non_empty_str(raw.get("event_id"), "event_id")
    visitor_id = _require_non_empty_str(raw.get("visitor_id"), "visitor_id")

    raw_channel = raw.get("channel")
    channel_source = default_channel if raw_channel is None else raw_channel
    channel = _require_non_empty_str(channel_source, "channel")

    utc_dt = parse_utc_timestamp(raw.get("timestamp"))
    return VisitEvent(
        event_id=event_id,
        visitor_id=visitor_id,
        channel=channel,
        utc_timestamp=utc_dt,
        utc_date=utc_dt.date().isoformat(),
    )
