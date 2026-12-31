"""Compatibility facade delegating to ``synapse_core.core.engine`` and ``synapse_core.storage``."""

from __future__ import annotations

import models
import project_memory
import providers
import synapse_core.core.engine as _core_engine
from synapse_core.common import (
    append_reason as _append_reason,
    clean_path_list as _clean_path_list,
    is_loopback_url as is_loopback,
    parse_json_list as _parse_json_list,
    today_utc,
    utc_now as now,
)
from synapse_core.storage.database import TASK_COLUMNS as _TASK_COLUMNS
from synapse_core.storage.task_repository import (
    as_task,
    clean_dep_list as _clean_dep_list,
    downstream_dependents as _downstream_dependents,
    field,
    get_task,
    insert_task as _insert_task,
    profiles,
    solver_chain_root_id as _solver_chain_root_id,
    split_depth as _split_depth,
)


def insert(db, data, benchmark=False):
    return _insert_task(db, data, benchmark=benchmark, available_providers_fn=lambda cfg: providers.available(cfg))


class Engine(_core_engine.Engine):
    """Compat subclass wiring legacy module-level monkeypatch hooks cleanly."""

    def __init__(self, path, base_dir=None):
        super().__init__(
            path,
            base_dir=base_dir,
            available_providers_fn=lambda cfg: providers.available(cfg),
            resolve_provider_fn=lambda cfg, wid: providers.resolve(cfg, wid),
            discover_fn=lambda p: models.discover(p),
            judge_online_fn=lambda p: models.judge_online(p),
            generate_fn=lambda t, fb, p: models.generate(t, fb, p),
            decision_fn=lambda pr, dl, j: models.decision(pr, dl, j),
            recall_memory_fn=lambda db, t: project_memory.recall(db, t),
        )


__all__ = [
    "Engine",
    "_TASK_COLUMNS",
    "_append_reason",
    "_clean_dep_list",
    "_clean_path_list",
    "_downstream_dependents",
    "_parse_json_list",
    "_solver_chain_root_id",
    "_split_depth",
    "as_task",
    "field",
    "get_task",
    "insert",
    "is_loopback",
    "now",
    "profiles",
    "today_utc",
]
