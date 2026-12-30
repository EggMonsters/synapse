"""Build dependency graph and ordering utilities."""

from __future__ import annotations

import heapq
from collections import deque
from typing import Iterable

from .model import CycleError, TargetSpec


class BuildGraph:
    """Directed acyclic graph of build targets and their dependencies."""

    def __init__(self) -> None:
        self._targets: dict[str, TargetSpec] = {}

    def set_target(self, spec: TargetSpec) -> None:
        """Register or replace a build target specification."""
        if not spec.name:
            raise ValueError("target name must be non-empty")
        self._targets[spec.name] = spec

    def update_input(self, name: str, input_fingerprint: str) -> None:
        """Update the input fingerprint of an existing target."""
        if name not in self._targets:
            raise KeyError(name)
        old = self._targets[name]
        self._targets[name] = TargetSpec(
            name=old.name,
            deps=old.deps,
            action=old.action,
            input_fingerprint=input_fingerprint,
        )

    def get_target(self, name: str) -> TargetSpec:
        """Return the specification for a target."""
        return self._targets[name]

    def target_names(self) -> list[str]:
        """Return all registered target names in sorted order."""
        return sorted(self._targets.keys())

    def _validate_dependencies(self) -> None:
        for spec in self._targets.values():
            for dep in spec.deps:
                if dep not in self._targets:
                    raise ValueError(f"target '{spec.name}' depends on unknown target '{dep}'")

    def direct_dependents(self, name: str) -> list[str]:
        """Return sorted names of targets directly depending on name."""
        if name not in self._targets:
            raise KeyError(name)
        return sorted(
            spec.name for spec in self._targets.values() if name in spec.deps
        )

    def transitive_dependents(self, names: Iterable[str]) -> set[str]:
        """Return all targets that directly or transitively depend on any target in names."""
        dependents_map: dict[str, list[str]] = {t: [] for t in self._targets}
        for spec in self._targets.values():
            for dep in spec.deps:
                if dep in dependents_map:
                    dependents_map[dep].append(spec.name)

        visited: set[str] = set()
        queue: deque[str] = deque()
        for seed in names:
            if seed in self._targets:
                for nxt in dependents_map[seed]:
                    if nxt not in visited:
                        visited.add(nxt)
                        queue.append(nxt)

        while queue:
            current = queue.popleft()
            for nxt in dependents_map[current]:
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append(nxt)

        return visited

    def topological_order(self) -> list[str]:
        """Compute a deterministic topological order, raising CycleError on cycles."""
        self._validate_dependencies()
        indegree: dict[str, int] = {name: 0 for name in self._targets}
        dependents: dict[str, list[str]] = {name: [] for name in self._targets}

        for spec in self._targets.values():
            seen_deps: set[str] = set()
            for dep in spec.deps:
                if dep not in seen_deps:
                    seen_deps.add(dep)
                    dependents[dep].append(spec.name)
                    indegree[spec.name] += 1

        heap: list[str] = [name for name, deg in indegree.items() if deg == 0]
        heapq.heapify(heap)
        order: list[str] = []

        while heap:
            current = heapq.heappop(heap)
            order.append(current)
            for nxt in dependents[current]:
                indegree[nxt] -= 1
                if indegree[nxt] == 0:
                    heapq.heappush(heap, nxt)

        if len(order) != len(self._targets):
            cyclic = sorted(set(self._targets.keys()) - set(order))
            raise CycleError(f"cyclic dependency detected involving: {', '.join(cyclic)}")

        return order
