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
    """Validate an `InventoryEvent` instance and its fields.

    Raises:
        TypeError: If `event` is not an `InventoryEvent`, if `event_id` or `sku`
            is not a `str`, or if `delta` is not an `int` (or is a `bool`).
        ValueError: If `event_id` or `sku` is empty or whitespace-only.
    """
    raise NotImplementedError("validate_event is not implemented")
