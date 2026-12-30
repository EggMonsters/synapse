"""Data models and validation for inventory ledger events and reports."""

from __future__ import annotations

from dataclasses import dataclass

REASON_DUPLICATE_EVENT_ID = "duplicate_event_id"
REASON_NEGATIVE_INVENTORY = "negative_inventory"


@dataclass(frozen=True, slots=True)
class InventoryEvent:
    """A single inventory movement event for a SKU."""

    event_id: str
    sku: str
    delta: int


@dataclass(frozen=True, slots=True)
class RejectedEvent:
    """Audit record describing a rejected inventory event and its reason."""

    event_id: str
    sku: str
    delta: int
    reason: str


@dataclass(frozen=True, slots=True)
class ItemDailySummary:
    """Aggregated daily inventory summary for a single SKU."""

    sku: str
    ending_balance: int
    total_in: int
    total_out: int
    accepted_count: int
    rejected_count: int


@dataclass(frozen=True, slots=True)
class DailyReport:
    """Sorted daily inventory summaries paired with rejection audit records."""

    items: tuple[ItemDailySummary, ...]
    rejections: tuple[RejectedEvent, ...]


def validate_event(event: InventoryEvent) -> InventoryEvent:
    """Validate an `InventoryEvent` instance and its fields."""
    if not isinstance(event, InventoryEvent):
        raise TypeError(f"event must be InventoryEvent, got {type(event).__name__}")
    if not isinstance(event.event_id, str):
        raise TypeError(f"event_id must be str, got {type(event.event_id).__name__}")
    if not event.event_id.strip():
        raise ValueError("event_id must be non-empty")
    if not isinstance(event.sku, str):
        raise TypeError(f"sku must be str, got {type(event.sku).__name__}")
    if not event.sku.strip():
        raise ValueError("sku must be non-empty")
    if isinstance(event.delta, bool) or not isinstance(event.delta, int):
        raise TypeError(f"delta must be int (not bool), got {type(event.delta).__name__}")
    return event
