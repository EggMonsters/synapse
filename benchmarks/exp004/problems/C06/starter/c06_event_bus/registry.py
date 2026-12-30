"""Ordered per-topic subscription registry."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from c06_event_bus.models import Subscription


class SubscriptionRegistry:
    """Stores topic subscriptions in registration order."""

    def __init__(self) -> None:
        raise NotImplementedError("SubscriptionRegistry.__init__ must be implemented")

    def subscribe(
        self,
        topic: str,
        subscriber_id: str,
        callback: Callable[[Any], Any],
    ) -> bool:
        """Register a subscriber on a topic; returns False if already registered."""
        raise NotImplementedError("SubscriptionRegistry.subscribe must be implemented")

    def unsubscribe(self, topic: str, subscriber_id: str) -> bool:
        """Remove a subscriber from a topic; returns False if not registered."""
        raise NotImplementedError("SubscriptionRegistry.unsubscribe must be implemented")

    def snapshot(self, topic: str) -> tuple[Subscription, ...]:
        """Return an immutable ordered snapshot of subscriptions for a topic."""
        raise NotImplementedError("SubscriptionRegistry.snapshot must be implemented")

    def list_subscribers(self, topic: str) -> list[str]:
        """Return active subscriber IDs for a topic in registration order."""
        raise NotImplementedError("SubscriptionRegistry.list_subscribers must be implemented")

    def topics(self) -> list[str]:
        """Return sorted topic names that have at least one active subscriber."""
        raise NotImplementedError("SubscriptionRegistry.topics must be implemented")
