"""Content-addressed artifact cache for verified read-only outputs with disk invalidation."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from synapse_core.cache.fingerprint import (
    compute_files_fingerprint,
    parse_stored_file_hashes,
    task_referenced_files,
)
from synapse_core.common import cursor_dicts, cursor_one_dict, table_exists, utc_now

ARTIFACT_KINDS = frozenset({"plan", "review", "docs"})
ARTIFACT_TTL_SECONDS = 7 * 86400


def init(db: sqlite3.Connection) -> None:
    """Create and migrate the ``artifact_cache`` SQLite table (idempotent)."""
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS artifact_cache (
            key TEXT PRIMARY KEY,
            task_id INTEGER,
            project TEXT,
            kind TEXT,
            model TEXT,
            revision TEXT,
            context_hash TEXT,
            output TEXT,
            created TEXT,
            hits INTEGER DEFAULT 0,
            file_hashes TEXT DEFAULT '{}',
            code_fingerprint TEXT DEFAULT ''
        )
        """
    )
    cols = {row[1] for row in db.execute("PRAGMA table_info(artifact_cache)").fetchall()}
    if "file_hashes" not in cols:
        db.execute("ALTER TABLE artifact_cache ADD COLUMN file_hashes TEXT DEFAULT '{}'")
    if "code_fingerprint" not in cols:
        db.execute("ALTER TABLE artifact_cache ADD COLUMN code_fingerprint TEXT DEFAULT ''")


def artifact_key(task: dict[str, Any]) -> str:
    """Return content-addressed SHA-256 key for eligible read-only tasks, or ``""``."""
    if task.get("lab") or task.get("parent") is not None:
        return ""
    project = (task.get("project") or "").strip()
    if not project or project == "默认项目":
        return ""
    if task.get("kind") not in ARTIFACT_KINDS:
        return ""
    payload = {
        "project": project,
        "kind": task["kind"],
        "prompt": (task.get("prompt") or "").strip(),
        "checks": (task.get("checks") or "").strip(),
        "context_hash": (task.get("context_hash") or "").strip(),
        "model": task.get("model") or "",
        "revision": task.get("revision") or "",
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def store_artifact(db: sqlite3.Connection, task: dict[str, Any], base_dir: str | Path | None = None) -> str:
    """Persist an approved read-only task output along with referenced disk file hashes."""
    key = artifact_key(task)
    output = (task.get("output") or "").strip()
    if not key or not output:
        return ""
    file_hashes, code_fp = compute_files_fingerprint(task_referenced_files(task), base_dir=base_dir)
    hashes_json = json.dumps(file_hashes, sort_keys=True, ensure_ascii=False)
    db.execute(
        """
        INSERT INTO artifact_cache (
            key,task_id,project,kind,model,revision,context_hash,output,created,hits,file_hashes,code_fingerprint
        )
        VALUES (?,?,?,?,?,?,?,?,?,0,?,?)
        ON CONFLICT(key) DO UPDATE SET
            task_id=excluded.task_id,
            output=excluded.output,
            created=excluded.created,
            file_hashes=excluded.file_hashes,
            code_fingerprint=excluded.code_fingerprint
        """,
        (
            key,
            task["id"],
            task["project"],
            task["kind"],
            task["model"],
            task["revision"],
            task.get("context_hash") or "",
            output,
            utc_now(),
            hashes_json,
            code_fp,
        ),
    )
    return key


def invalidate_artifact(db: sqlite3.Connection, task: dict[str, Any]) -> bool:
    """Evict a cached artifact when a task with the same key is rejected."""
    key = artifact_key(task)
    if not key:
        return False
    return db.execute("DELETE FROM artifact_cache WHERE key=?", (key,)).rowcount > 0


def lookup_artifact(
    db: sqlite3.Connection,
    task: dict[str, Any],
    ttl_seconds: int | None = ARTIFACT_TTL_SECONDS,
    base_dir: str | Path | None = None,
) -> dict[str, Any] | None:
    """Return cached verified output if key, TTL, and disk source hashes all remain valid."""
    if task.get("no_cache"):
        return None
    key = artifact_key(task)
    if not key:
        return None
    row = cursor_one_dict(db.execute("SELECT * FROM artifact_cache WHERE key=?", (key,)))
    if not row or not row.get("output"):
        return None
    if ttl_seconds is not None and row.get("created"):
        try:
            created_at = datetime.fromisoformat(row["created"])
            if (datetime.now(timezone.utc) - created_at).total_seconds() > ttl_seconds:
                db.execute("DELETE FROM artifact_cache WHERE key=?", (key,))
                return None
        except ValueError:
            pass

    stored_hashes = parse_stored_file_hashes(row.get("file_hashes"))
    ref_paths = task_referenced_files(task)
    paths_to_verify = sorted(set(stored_hashes.keys()) | set(ref_paths))
    if stored_hashes or (base_dir is not None and paths_to_verify) or paths_to_verify:
        current_hashes, _ = compute_files_fingerprint(paths_to_verify, base_dir=base_dir)
        if (stored_hashes or current_hashes) and current_hashes != stored_hashes:
            db.execute("DELETE FROM artifact_cache WHERE key=?", (key,))
            return None

    db.execute("UPDATE artifact_cache SET hits=hits+1 WHERE key=?", (key,))
    return dict(task_id=row["task_id"], output=row["output"])


def verify_artifact_cache(
    db: sqlite3.Connection,
    base_dir: str | Path | None = None,
    ttl_seconds: int | None = ARTIFACT_TTL_SECONDS,
) -> dict[str, Any]:
    """Inspect all cached artifacts against TTL and disk file hashes without mutating DB."""
    if not table_exists(db, "artifact_cache"):
        return {"total": 0, "valid": 0, "stale": 0, "stale_keys": []}

    rows = cursor_dicts(db.execute("SELECT * FROM artifact_cache ORDER BY created DESC, key ASC"))
    stale_keys: list[str] = []
    now_dt = datetime.now(timezone.utc)
    for row in rows:
        is_stale = False
        created = row.get("created") or ""
        if ttl_seconds is not None and created:
            try:
                if (now_dt - datetime.fromisoformat(created)).total_seconds() > ttl_seconds:
                    is_stale = True
            except ValueError:
                pass
        if not is_stale:
            stored_hashes = parse_stored_file_hashes(row.get("file_hashes"))
            if stored_hashes:
                current_hashes, _ = compute_files_fingerprint(list(stored_hashes.keys()), base_dir=base_dir)
                if current_hashes != stored_hashes:
                    is_stale = True
        if is_stale:
            stale_keys.append(row["key"])

    total = len(rows)
    stale = len(stale_keys)
    return {
        "total": total,
        "valid": total - stale,
        "stale": stale,
        "stale_keys": stale_keys,
    }
