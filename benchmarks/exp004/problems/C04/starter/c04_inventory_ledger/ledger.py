"""Stateful inventory ledger with global deduplication and balance invariants."""

from __future__ import annotations

from collections.abc import Iterable

from .models import (
    REASON_DUPLICATE_EVENT_ID,
    REASON_NEGATIVE_INVENTORY,
    InventoryEvent,
    ItemDailySummary,
    RejectedEvent,
    validate_event,
)


class InventoryLedger:
    """Tracks per-SKU stock balances while enforcing global `event_id` uniqueness."""

    def __init__(self) -> None:
        """Initialize an empty inventory ledger."""
        raise NotImplementedError("InventoryLedger.__init__ is not implemented")

    def apply(self, event: InventoryEvent) -> bool:
        """Apply a single inventory event.

        Returns `True` if accepted, or `False` if rejected for duplicate `event_id`
        or insufficient balance. A rejected negative-balance event still consumes
        its `event_id` globally.

        Raises:
            TypeError: If `event` or its fields have invalid types.
            ValueError: If `event_id` or `sku` is blank.
        """
        raise NotImplementedError("InventoryLedger.apply is not implemented")

    def apply_all(self, events: Iterable[InventoryEvent]) -> None:
        """Apply a sequence or iterable of inventory events in order.

        Raises:
            TypeError: If `events` is a bare `str`/`bytes` or contains invalid items.
        """
        raise NotImplementedError("InventoryLedger.apply_all is not implemented")

    def balance_of(self, sku: str) -> int:
        """Return the current balance for `sku` (`0` if unseen).

        Raises:
            TypeError: If `sku` is not a `str`.
        """
        raise NotImplementedError("InventoryLedger.balance_of is not implemented")

    def has_seen_event_id(self, event_id: str) -> bool:
        """Return whether `event_id` has been consumed globally.

        Raises:
            TypeError: If `event_id` is not a `str`.
        """
        raise NotImplementedError("InventoryLedger.has_seen_event_id is not implemented")

    def rejections(self) -> tuple[RejectedEvent, ...]:
        """Return all rejected events recorded so far in arrival order."""
        raise NotImplementedError("InventoryLedger.rejections is not implemented")

    def summaries(self) -> tuple[ItemDailySummary, ...]:
        """Return `ItemDailySummary` records for all seen SKUs sorted ascending by SKU."""
        raise NotImplementedError("InventoryLedger.summaries is not implemented")
