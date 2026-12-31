"""Multi-strategy Solver, Progress Detector, Loop Guard, Escalations, and Planner."""

from synapse_core.solver.decompose import build_auto_subtasks
from synapse_core.solver.errors import (
    ERROR_TYPES,
    classify_error,
    hash_error,
    hash_output,
    normalize_paths,
    parse_worker_signal,
)
from synapse_core.solver.escalation import (
    build_escalation_report,
    escalate_task,
    list_escalations,
    resolve_escalation,
)
from synapse_core.solver.progress import choose_next_step, evaluate_progress
from synapse_core.solver.store import (
    ESCALATION_STATUSES,
    EVENT_LEVELS,
    EVENT_RETENTION,
    init,
    list_attempts,
    log_event,
    lookup_experience,
    recent_events,
    record_attempt,
    record_experience,
    snapshot,
)
from synapse_core.solver.strategies import (
    DEFAULT_STRATEGY_MODE,
    ESCALATION_LADDER,
    MODE_LABELS,
    STRATEGIES,
    STRATEGY_LABELS,
    STRATEGY_MODES,
    mode_policy,
    strategy_directive,
)

__all__ = [
    "DEFAULT_STRATEGY_MODE",
    "ERROR_TYPES",
    "ESCALATION_LADDER",
    "ESCALATION_STATUSES",
    "EVENT_LEVELS",
    "EVENT_RETENTION",
    "MODE_LABELS",
    "STRATEGIES",
    "STRATEGY_LABELS",
    "STRATEGY_MODES",
    "build_auto_subtasks",
    "build_escalation_report",
    "choose_next_step",
    "classify_error",
    "escalate_task",
    "evaluate_progress",
    "hash_error",
    "hash_output",
    "init",
    "list_attempts",
    "list_escalations",
    "log_event",
    "lookup_experience",
    "normalize_paths",
    "mode_policy",
    "parse_worker_signal",
    "recent_events",
    "record_attempt",
    "record_experience",
    "resolve_escalation",
    "snapshot",
    "strategy_directive",
]
