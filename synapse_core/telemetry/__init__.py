"""Telemetry collection, 8-domain analytics, APM monitoring, and offline research packages."""

from synapse_core.telemetry.perf_monitor import PerfMonitor, snapshot
from synapse_core.telemetry.telemetry_core import (
    TELEMETRY_COLUMNS,
    TelemetryCollector,
    classify_reason,
    compute_analytics,
    export_records,
    generate_recommendations,
    init,
    is_local_worker,
    list_experiments,
    load_provider_meta,
    prune,
    redact_text,
    sanitize_payload,
    sanitize_record,
    save_experiment,
)

__all__ = [
    "PerfMonitor",
    "TELEMETRY_COLUMNS",
    "TelemetryCollector",
    "classify_reason",
    "compute_analytics",
    "export_records",
    "generate_recommendations",
    "init",
    "is_local_worker",
    "list_experiments",
    "load_provider_meta",
    "prune",
    "redact_text",
    "sanitize_payload",
    "sanitize_record",
    "save_experiment",
    "snapshot",
]
