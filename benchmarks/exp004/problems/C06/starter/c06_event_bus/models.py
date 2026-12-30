"""Models and validators for the event bus."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Subscription:
    """Represents a single subscriber registration on a topic."""

    topic: str
    subscriber_id: str
    callback: Callable[[Any], Any]


@dataclass(frozen=True)
class DeliveryError:
    """Captures an exception raised by a subscriber callback during broadcast."""

    topic: str
    subscriber_id: str
    error_type: str
    message: str


@dataclass(frozen=True)
class PublishReport:
    """Summarizes the outcome of broadcasting a payload to a topic."""

    topic: str
    attempted: int
    delivered: int
    errors: tuple[DeliveryError, ...]


def validate_topic(topic: str) -> str:
    """Validate and normalize a topic name."""
    raise NotImplementedError("validate_topic must be implemented")


def validate_subscriber_id(subscriber_id: str) -> str:
    """Validate and normalize a subscriber identifier."""
    raise NotImplementedError("validate_subscriber_id must be implemented")


def validate_callback(callback: Any) -> Callable[[Any], Any]:
    """Validate that callback is callable."""
    raise NotImplementedError("validate_callback must be implemented")
