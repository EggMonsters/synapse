"""JSON snapshot serialization and validation for the priority job queue."""

from __future__ import annotations

import json
from collections.abc import Sequence

from c08_job_queue.models import (
    Job,
    QueueEntry,
    QueueError,
    SnapshotError,
    validate_job_id,
    validate_priority,
)
from c08_job_queue.ordering import sort_entries

SNAPSHOT_VERSION = 1


def _validate_non_negative_int(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise SnapshotError(f"{field_name} must be a non-negative int")
    return value


def serialize_snapshot(entries: Sequence[QueueEntry], next_seq: int) -> str:
    """Serialize queue entries and next_seq into a JSON snapshot string."""
    validated_next_seq = _validate_non_negative_int(next_seq, "next_seq")
    ordered = sort_entries(entries)
    payload = {
        "version": SNAPSHOT_VERSION,
        "next_seq": validated_next_seq,
        "entries": [
            {
                "job_id": entry.job.job_id,
                "priority": entry.job.priority,
                "payload": entry.job.payload,
                "seq": entry.seq,
            }
            for entry in ordered
        ],
    }
    try:
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError) as exc:
        raise SnapshotError(f"failed to serialize snapshot: {exc}") from exc


def deserialize_snapshot(raw: str) -> tuple[list[QueueEntry], int]:
    """Parse and strictly validate a JSON snapshot string."""
    if not isinstance(raw, str):
        raise SnapshotError("snapshot must be a JSON string")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SnapshotError(f"invalid snapshot JSON: {exc}") from exc

    if not isinstance(data, dict):
        raise SnapshotError("snapshot root must be a JSON object")

    version = data.get("version")
    if isinstance(version, bool) or version != SNAPSHOT_VERSION:
        raise SnapshotError(f"unsupported snapshot version: {version!r}")

    next_seq = _validate_non_negative_int(data.get("next_seq"), "next_seq")

    raw_entries = data.get("entries")
    if not isinstance(raw_entries, list):
        raise SnapshotError("snapshot entries must be a list")

    entries: list[QueueEntry] = []
    seen_ids: set[str] = set()
    seen_seqs: set[int] = set()
    required_keys = {"job_id", "priority", "payload", "seq"}

    for item in raw_entries:
        if not isinstance(item, dict):
            raise SnapshotError("each snapshot entry must be an object")
        if not required_keys.issubset(item.keys()):
            raise SnapshotError("snapshot entry is missing required fields")
        try:
            job_id = validate_job_id(item["job_id"])
            priority = validate_priority(item["priority"])
        except QueueError as exc:
            raise SnapshotError(str(exc)) from exc

        seq = _validate_non_negative_int(item["seq"], "seq")
        if seq >= next_seq:
            raise SnapshotError(f"entry seq {seq} must be less than next_seq {next_seq}")
        if job_id in seen_ids:
            raise SnapshotError(f"duplicate job_id in snapshot: {job_id!r}")
        if seq in seen_seqs:
            raise SnapshotError(f"duplicate seq in snapshot: {seq}")

        seen_ids.add(job_id)
        seen_seqs.add(seq)
        entries.append(
            QueueEntry(
                job=Job(job_id=job_id, priority=priority, payload=item["payload"]),
                seq=seq,
            )
        )

    return sort_entries(entries), next_seq
