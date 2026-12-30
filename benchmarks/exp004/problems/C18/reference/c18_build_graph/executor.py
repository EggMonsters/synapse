"""Incremental build executor with atomic snapshot publication."""

from __future__ import annotations

import copy
from typing import Any

from .graph import BuildGraph
from .model import BuildExecutionError, BuildResult
from .planner import ChangePlanner
from .store import SnapshotStore


class BuildExecutor:
    """Runs incremental builds over a BuildGraph and publishes snapshots atomically."""

    def __init__(
        self,
        graph: BuildGraph,
        store: SnapshotStore | None = None,
        planner: ChangePlanner | None = None,
    ) -> None:
        self._graph = graph
        self._store = store if store is not None else SnapshotStore()
        self._planner = planner if planner is not None else ChangePlanner()

    @property
    def store(self) -> SnapshotStore:
        return self._store

    def build(self) -> BuildResult:
        """Execute all stale targets and publish the snapshot only if all succeed."""
        topo = self._graph.topological_order()
        previous = self._store.current()
        plan = self._planner.plan(self._graph, previous)

        if not plan:
            return BuildResult(
                executed=[],
                skipped=list(topo),
                snapshot_version=previous.version,
            )

        active_names = set(topo)
        staged_outputs: dict[str, Any] = {
            k: copy.deepcopy(v) for k, v in previous.outputs.items() if k in active_names
        }
        staged_fingerprints: dict[str, str] = {
            k: v for k, v in previous.input_fingerprints.items() if k in active_names
        }
        staged_deps: dict[str, tuple[str, ...]] = {
            k: v for k, v in previous.dep_signatures.items() if k in active_names
        }

        executed: list[str] = []
        for name in plan:
            spec = self._graph.get_target(name)
            dep_outputs = {dep: copy.deepcopy(staged_outputs[dep]) for dep in spec.deps}
            try:
                result = spec.action(dep_outputs)
            except Exception as exc:
                raise BuildExecutionError(f"target '{name}' failed: {exc}") from exc
            staged_outputs[name] = result
            staged_fingerprints[name] = spec.input_fingerprint
            staged_deps[name] = spec.deps
            executed.append(name)

        published = self._store.commit(staged_fingerprints, staged_deps, staged_outputs)
        executed_set = set(executed)
        skipped = [name for name in topo if name not in executed_set]
        return BuildResult(
            executed=executed,
            skipped=skipped,
            snapshot_version=published.version,
        )
