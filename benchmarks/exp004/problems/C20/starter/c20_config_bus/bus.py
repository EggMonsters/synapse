"""Multi-source configuration bus coordinating reload, snapshots, and rollback."""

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
    """Loads multi-source configurations, tracks snapshots, and notifies subscribers."""

    def __init__(
        self,
        validator: ConfigValidator | None = None,
        hub: SubscriberHub | None = None,
    ) -> None:
        self._validator = validator if validator is not None else ConfigValidator()
        self._hub = hub if hub is not None else SubscriberHub()
        self._active_data: dict[str, Any] = {}
        initial = ConfigSnapshot.create(version=0, data=self._active_data, sources=())
        self._current = initial
        self._history: list[ConfigSnapshot] = [initial]

    @property
    def version(self) -> int:
        return self._current.version

    def current_snapshot(self) -> ConfigSnapshot:
        """Return the currently active configuration snapshot."""
        return self._current

    def history(self) -> tuple[ConfigSnapshot, ...]:
        """Return the tuple of historical snapshots."""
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
        """Parse, merge, validate, and publish a sequence of configuration sources."""
        merged: dict[str, Any] = {}
        applied_sources: list[str] = []
        last_dispatch = DispatchReport(notified=[], errors=[])

        for source in sources:
            parsed = parse_source(source)
            merged = deep_merge(merged, parsed)
            applied_sources.append(source.name)
            self._active_data = merged
            next_snapshot = ConfigSnapshot.create(
                version=self._current.version + 1,
                data=self._active_data,
                sources=applied_sources,
            )
            self._current = next_snapshot
            self._history.append(next_snapshot)
            last_dispatch = self._hub.notify(next_snapshot)

        self._validator.validate(self._active_data)
        return ReloadResult(changed=True, snapshot=self._current, dispatch=last_dispatch)

    def rollback(self, target_version: int | None = None) -> ReloadResult:
        """Roll back to a prior snapshot version."""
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

        self._active_data = target.to_dict()
        restored = ConfigSnapshot.create(
            version=self._current.version + 1,
            data=self._active_data,
            sources=target.sources,
        )
        self._current = restored
        self._history.append(restored)
        report = self._hub.notify(restored)
        return ReloadResult(changed=True, snapshot=restored, dispatch=report)
