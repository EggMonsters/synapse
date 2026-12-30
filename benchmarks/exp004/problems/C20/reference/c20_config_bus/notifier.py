"""Ordered subscriber hub with fault-isolated snapshot dispatch."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from .snapshot import ConfigSnapshot


@dataclass(frozen=True)
class SubscriberError:
    """Captures an exception raised by a subscriber callback."""

    subscriber_id: str
    error: Exception


@dataclass(frozen=True)
class DispatchReport:
    """Summary of a notification broadcast."""

    notified: list[str]
    errors: list[SubscriberError]


class SubscriberHub:
    """Manages ordered subscriptions and dispatches snapshot updates with isolation."""

    def __init__(self) -> None:
        self._counter = 0
        self._subscribers: dict[str, Callable[[ConfigSnapshot], None]] = {}

    def subscribe(
        self,
        callback: Callable[[ConfigSnapshot], None],
        subscriber_id: str | None = None,
    ) -> str:
        """Register a subscriber callback and return its identifier."""
        if subscriber_id is None:
            self._counter += 1
            sid = f"sub-{self._counter}"
            while sid in self._subscribers:
                self._counter += 1
                sid = f"sub-{self._counter}"
        else:
            sid = subscriber_id
        self._subscribers[sid] = callback
        return sid

    def unsubscribe(self, subscriber_id: str) -> bool:
        """Remove a subscriber by identifier."""
        return self._subscribers.pop(subscriber_id, None) is not None

    def notify(self, snapshot: ConfigSnapshot) -> DispatchReport:
        """Notify all registered subscribers in order, isolating callback failures."""
        notified: list[str] = []
        errors: list[SubscriberError] = []
        for sid, callback in list(self._subscribers.items()):
            try:
                callback(snapshot)
                notified.append(sid)
            except Exception as exc:
                errors.append(SubscriberError(subscriber_id=sid, error=exc))
        return DispatchReport(notified=notified, errors=errors)
