"""Prefix hashing, decision cache, artifact cache, source fingerprints, and affinity routing."""

from synapse_core.cache.affinity import affinity_score, select_next_task, task_affinity
from synapse_core.cache.artifact_cache import (
    ARTIFACT_KINDS,
    ARTIFACT_TTL_SECONDS,
    artifact_key,
    init,
    invalidate_artifact,
    lookup_artifact,
    store_artifact,
    verify_artifact_cache,
)
from synapse_core.cache.decision_cache import (
    HIGH_RISK_WORDS,
    lookup_decision_cache,
    scope_profile,
)
from synapse_core.cache.fingerprint import (
    compute_files_fingerprint,
    parse_stored_file_hashes,
    task_referenced_files,
)
from synapse_core.cache.prefix import FILE_HEADER_RE, context_hash, extract_files, normalize_context

__all__ = [
    "ARTIFACT_KINDS",
    "ARTIFACT_TTL_SECONDS",
    "FILE_HEADER_RE",
    "HIGH_RISK_WORDS",
    "affinity_score",
    "artifact_key",
    "compute_files_fingerprint",
    "context_hash",
    "extract_files",
    "init",
    "invalidate_artifact",
    "lookup_artifact",
    "lookup_decision_cache",
    "normalize_context",
    "parse_stored_file_hashes",
    "scope_profile",
    "select_next_task",
    "store_artifact",
    "task_affinity",
    "task_referenced_files",
    "verify_artifact_cache",
]
