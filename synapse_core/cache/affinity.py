"""Prefix-cache affinity scoring with starvation guard for queue claiming."""

from __future__ import annotations

from typing import Any

from synapse_core.common import extract_context_files


def task_affinity(task: dict[str, Any]) -> dict[str, Any]:
    """Return structured affinity signature used by cache-aware queue claiming."""
    project = (task.get("project") or "默认项目").strip()
    ctx_hash = (task.get("context_hash") or "").strip()
    files = extract_context_files(task.get("context") or "") or extract_context_files(task.get("prompt") or "")
    kind = task.get("planned") or task.get("kind") or "auto"
    return {
        "project": project,
        "context_hash": ctx_hash,
        "files": frozenset(files),
        "kind": kind,
    }


def affinity_score(candidate: dict[str, Any], last: dict[str, Any] | None) -> int:
    """Estimate prefix-cache reuse potential between ``candidate`` and ``last`` affinity."""
    if not last:
        return 0
    cand = task_affinity(candidate)
    if cand["project"] != last["project"]:
        return 0
    if cand["context_hash"] and cand["context_hash"] == last["context_hash"]:
        return 100
    if cand["files"] and last["files"] and (cand["files"] & last["files"]):
        return 70
    if cand["context_hash"] or last["context_hash"]:
        return 0
    if cand["project"] != "默认项目":
        if cand["kind"] != "auto" and cand["kind"] == last["kind"]:
            return 40
        return 20
    return 0


def select_next_task(
    candidates: list[dict[str, Any]],
    last: dict[str, Any] | None,
    skip_counts: dict[int, int],
    max_skips: int = 3,
) -> tuple[dict[str, Any] | None, bool]:
    """Pick the highest-affinity task within the top (lab, priority) tier without starvation."""
    if not candidates:
        return None, False
    first = candidates[0]
    if len(candidates) == 1 or not last:
        return first, False

    tier_lab = first.get("lab", 0)
    tier_prio = int(first.get("priority") or 0)
    same_tier = [
        c
        for c in candidates
        if c.get("lab", 0) == tier_lab and int(c.get("priority") or 0) == tier_prio
    ]
    if len(same_tier) <= 1:
        return first, False

    oldest_id = first["id"]
    if skip_counts.get(oldest_id, 0) >= max_skips:
        return first, False

    base_score = affinity_score(first, last)
    best = first
    best_score = base_score
    for cand in same_tier[1:]:
        score = affinity_score(cand, last)
        if score > best_score:
            best = cand
            best_score = score

    if best["id"] != oldest_id and best_score > base_score:
        skip_counts[oldest_id] = skip_counts.get(oldest_id, 0) + 1
        return best, True
    return first, False
