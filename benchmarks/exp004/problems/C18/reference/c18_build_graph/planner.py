"""Incremental change planner for build targets."""

from __future__ import annotations

from .graph import BuildGraph
from .model import BuildSnapshot


class ChangePlanner:
    """Determines the deduplicated topological list of stale targets."""

    def plan(self, graph: BuildGraph, snapshot: BuildSnapshot) -> list[str]:
        """Return the ordered, deduplicated list of targets to execute."""
        topo = graph.topological_order()
        direct_dirty: set[str] = set()

        for name in topo:
            spec = graph.get_target(name)
            if name not in snapshot.outputs:
                direct_dirty.add(name)
            elif snapshot.input_fingerprints.get(name) != spec.input_fingerprint:
                direct_dirty.add(name)
            elif snapshot.dep_signatures.get(name) != spec.deps:
                direct_dirty.add(name)

        if not direct_dirty:
            return []

        all_dirty = direct_dirty | graph.transitive_dependents(direct_dirty)
        return [name for name in topo if name in all_dirty]
