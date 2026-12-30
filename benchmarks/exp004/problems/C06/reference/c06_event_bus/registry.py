"""Ordered per-topic subscription registry."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from c06_event_bus.models import (
    Subscription,
    validate_callback,
    validate_subscriber_id,
    validate_topic,
)


class SubscriptionRegistry:
    """Stores topic subscriptions in registration order."""

    def __init__(self) -> None:
        self._topics: dict[str, dict[str, Subscription]] = {}

    def subscribe(
        self,
        topic: str,
        subscriber_id: str,
        callback: Callable[[Any], Any],
    ) -> bool:
        """Register a subscriber on a topic; returns False if already registered."""
        norm_topic = validate_topic(topic)
        norm_id = validate_subscriber_id(subscriber_id)
        cb = validate_callback(callback)

        topic_subs = self._topics.setdefault(norm_topic, {})
        if norm_id in topic_subs:
            return False
        topic_subs[norm_id] = Subscription(
            topic=norm_topic,
            subscriber_id=norm_id,
            callback=cb,
        )
        return True

    def unsubscribe(self, topic: str, subscriber_id: str) -> bool:
        """Remove a subscriber from a topic; returns False if not registered."""
        norm_topic = validate_topic(topic)
        norm_id = validate_subscriber_id(subscriber_id)

        topic_subs = self._topics.get(norm_topic)
        if topic_subs is None or norm_id not in topic_subs:
            return False
        del topic_subs[norm_id]
        if not topic_subs:
            del self._topics[norm_topic]
        return True

    def snapshot(self, topic: str) -> tuple[Subscription, ...]:
        """Return an immutable ordered snapshot of subscriptions for a topic."""
        norm_topic = validate_topic(topic)
        topic_subs = self._topics.get(norm_topic)
        if not topic_subs:
            return ()
        return tuple(topic_subs.values())

    def list_subscribers(self, topic: str) -> list[str]:
        """Return active subscriber IDs for a topic in registration order."""
        norm_topic = validate_topic(topic)
        topic_subs = self._topics.get(norm_topic)
        if not topic_subs:
            return []
        return list(topic_subs.keys())

    def topics(self) -> list[str]:
        """Return sorted topic names that have at least one active subscriber."""
        return sorted(self._topics.keys())
