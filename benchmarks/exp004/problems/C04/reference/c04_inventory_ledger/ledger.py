"""Stateful inventory ledger with global deduplication and balance invariants."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from .models import (
    REASON_DUPLICATE_EVENT_ID,
    REASON_NEGATIVE_INVENTORY,
    InventoryEvent,
    ItemDailySummary,
    RejectedEvent,
    validate_event,
)


@dataclass(slots=True)
class _SkuAccumulator:
    ending_balance: int = 0
    total_in: int = 0
    total_out: int = 0
    accepted_count: int = 0
    rejected_count: int = 0


class InventoryLedger:
    """Tracks per-SKU stock balances while enforcing global `event_id` uniqueness."""

    def __init__(self) -> None:
        self._seen_ids: set[str] = set()
        self._items: dict[str, _SkuAccumulator] = {}
        self._rejections: list[RejectedEvent] = []

    def _get_acc(self, sku: str) -> _SkuAccumulator:
        acc = self._items.get(sku)
        if acc is None:
            acc = _SkuAccumulator()
            self._items[sku] = acc
        return acc

    def apply(self, event: InventoryEvent) -> bool:
        validated = validate_event(event)
        acc = self._get_acc(validated.sku)

        if validated.event_id in self._seen_ids:
            acc.rejected_count += 1
            self._rejections.append(
                RejectedEvent(
                    event_id=validated.event_id,
                    sku=validated.sku,
                    delta=validated.delta,
                    reason=REASON_DUPLICATE_EVENT_ID,
                )
            )
            return False

        self._seen_ids.add(validated.event_id)
        next_balance = acc.ending_balance + validated.delta
        if next_balance < 0:
            acc.rejected_count += 1
            self._rejections.append(
                RejectedEvent(
                    event_id=validated.event_id,
                    sku=validated.sku,
                    delta=validated.delta,
                    reason=REASON_NEGATIVE_INVENTORY,
                )
            )
            return False

        acc.ending_balance = next_balance
        if validated.delta > 0:
            acc.total_in += validated.delta
        elif validated.delta < 0:
            acc.total_out += -validated.delta
        acc.accepted_count += 1
        return True

    def apply_all(self, events: Iterable[InventoryEvent]) -> None:
        if isinstance(events, (str, bytes)):
            raise TypeError("events must be an iterable of InventoryEvent")
        for event in events:
            self.apply(event)

    def balance_of(self, sku: str) -> int:
        if not isinstance(sku, str):
            raise TypeError(f"sku must be str, got {type(sku).__name__}")
        acc = self._items.get(sku)
        return 0 if acc is None else acc.ending_balance

    def has_seen_event_id(self, event_id: str) -> bool:
        if not isinstance(event_id, str):
            raise TypeError(f"event_id must be str, got {type(event_id).__name__}")
        return event_id in self._seen_ids

    def rejections(self) -> tuple[RejectedEvent, ...]:
        return tuple(self._rejections)

    def summaries(self) -> tuple[ItemDailySummary, ...]:
        return tuple(
            ItemDailySummary(
                sku=sku,
                ending_balance=acc.ending_balance,
                total_in=acc.total_in,
                total_out=acc.total_out,
                accepted_count=acc.accepted_count,
                rejected_count=acc.rejected_count,
            )
            for sku, acc in sorted(self._items.items())
        )
