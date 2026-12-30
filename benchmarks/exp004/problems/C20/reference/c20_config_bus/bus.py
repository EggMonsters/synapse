"""Atomic multi-source configuration bus coordinating reload, snapshots, and rollback."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Sequence

from .notifier import DispatchReport, SubscriberHub
from .parser import ConfigSource, deep_merge, parse_source
from .snapshot import ConfigSnapshot
from .validator import ConfigValidator


@dataclass(frozen=True)
class ReloadResult:
    """Outcome of a configuration reload or rollback operation."""

    changed: bool
    snapshot: ConfigSnapshot
    dispatch: DispatchReport


class ConfigBus:
    """Loads multi-source configurations atomically, publishing immutable snapshots."""

    def __init__(
        self,
        validator: ConfigValidator | None = None,
        hub: SubscriberHub | None = None,
    ) -> None:
        self._validator = validator if validator is not None else ConfigValidator()
        self._hub = hub if hub is not None else SubscriberHub()
        initial = ConfigSnapshot.create(version=0, data={}, sources=())
        self._current = initial
        self._history: list[ConfigSnapshot] = [initial]

    @property
    def version(self) -> int:
        return self._current.version

    def current_snapshot(self) -> ConfigSnapshot:
        """Return the currently active immutable configuration snapshot."""
        return self._current

    def history(self) -> tuple[ConfigSnapshot, ...]:
        """Return the tuple of historical immutable snapshots."""
        return tuple(self._history)

    def subscribe(
        self,
        callback: Callable[[ConfigSnapshot], None],
        subscriber_id: str | None = None,
    ) -> str:
        """Register a configuration subscriber."""
        return self._hub.subscribe(callback, subscriber_id=subscriber_id)

    def unsubscribe(self, subscriber_id: str) -> bool:
        """Unregister a configuration subscriber."""
        return self._hub.unsubscribe(subscriber_id)

    def reload(self, sources: Sequence[ConfigSource]) -> ReloadResult:
        """Atomically parse, merge, validate, and publish a multi-source configuration."""
        candidate: dict[str, Any] = {}
        source_names: list[str] = []

        for source in sources:
            parsed = parse_source(source)
            candidate = deep_merge(candidate, parsed)
            source_names.append(source.name)

        self._validator.validate(candidate)

        if candidate == self._current.to_dict():
            return ReloadResult(
                changed=False,
                snapshot=self._current,
                dispatch=DispatchReport(notified=[], errors=[]),
            )

        next_snapshot = ConfigSnapshot.create(
            version=self._current.version + 1,
            data=candidate,
            sources=source_names,
        )
        self._current = next_snapshot
        self._history.append(next_snapshot)
        report = self._hub.notify(next_snapshot)
        return ReloadResult(changed=True, snapshot=next_snapshot, dispatch=report)

    def rollback(self, target_version: int | None = None) -> ReloadResult:
        """Atomically roll back to a prior snapshot version."""
        if len(self._history) < 2:
            raise ValueError("no previous snapshot available to roll back")

        target: ConfigSnapshot | None = None
        if target_version is None:
            target = self._history[-2]
        else:
            for snap in self._history:
                if snap.version == target_version:
                    target = snap
                    break
        if target is None:
            raise ValueError(f"unknown target_version: {target_version}")

        target_data = target.to_dict()
        if target_data == self._current.to_dict():
            return ReloadResult(
                changed=False,
                snapshot=self._current,
                dispatch=DispatchReport(notified=[], errors=[]),
            )

        restored = ConfigSnapshot.create(
            version=self._current.version + 1,
            data=target_data,
            sources=target.sources,
        )
        self._current = restored
        self._history.append(restored)
        report = self._hub.notify(restored)
        return ReloadResult(changed=True, snapshot=restored, dispatch=report)
