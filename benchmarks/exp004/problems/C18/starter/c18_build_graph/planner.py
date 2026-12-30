"""Incremental change planner for build targets."""

from __future__ import annotations

from .graph import BuildGraph
from .model import BuildSnapshot


class ChangePlanner:
    """Determines which targets must be rebuilt relative to a published snapshot."""

    def plan(self, graph: BuildGraph, snapshot: BuildSnapshot) -> list[str]:
        """Return the ordered list of targets to execute."""
        topo = graph.topological_order()
        changed: list[str] = []

        for name in topo:
            spec = graph.get_target(name)
            if name not in snapshot.outputs:
                changed.append(name)
            elif snapshot.input_fingerprints.get(name) != spec.input_fingerprint:
                changed.append(name)
            elif snapshot.dep_signatures.get(name) != spec.deps:
                changed.append(name)

        planned: list[str] = list(changed)
        for name in changed:
            for dep_target in graph.direct_dependents(name):
                if dep_target not in changed:
                    planned.append(dep_target)

        return planned
