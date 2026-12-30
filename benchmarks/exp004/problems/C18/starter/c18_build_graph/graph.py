"""Build dependency graph and ordering utilities."""

from __future__ import annotations

from collections import deque
from typing import Iterable

from .model import CycleError, TargetSpec


class BuildGraph:
    """Directed graph of build targets and their dependencies."""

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
        """Return downstream targets affected by changes to names."""
        result: set[str] = set()
        for name in names:
            if name in self._targets:
                result.update(self.direct_dependents(name))
        return result

    def topological_order(self) -> list[str]:
        """Compute a dependency-first ordering of targets."""
        self._validate_dependencies()
        indegree: dict[str, int] = {name: 0 for name in self._targets}
        dependents: dict[str, list[str]] = {name: [] for name in self._targets}

        for spec in self._targets.values():
            for dep in spec.deps:
                dependents[dep].append(spec.name)
                indegree[spec.name] += 1

        ready = deque(sorted(name for name, deg in indegree.items() if deg == 0))
        order: list[str] = []

        while ready:
            current = ready.popleft()
            order.append(current)
            for nxt in sorted(dependents[current]):
                indegree[nxt] -= 1
                if indegree[nxt] == 0:
                    ready.append(nxt)

        return order
