"""SQLite WAL connection manager, schema initialization, and additive column migrations."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import synapse_core.cache.artifact_cache as artifact_cache_mod
import synapse_core.providers.config as provider_config
import synapse_core.solver.planner as planner_mod
import synapse_core.solver.store as solver_store
from synapse_core.common import utc_now

TASK_COLUMNS: tuple[tuple[str, str], ...] = (
    ("worker", "TEXT DEFAULT 'local'"),
    ("judge", "TEXT DEFAULT 'jev'"),
    ("mode", "TEXT DEFAULT 'async'"),
    ("deadline", "INTEGER DEFAULT 5"),
    ("planned", "TEXT DEFAULT ''"),
    ("revision", "TEXT DEFAULT 'local'"),
    ("prompt_tokens", "INTEGER"),
    ("cached_tokens", "INTEGER"),
    ("context", "TEXT DEFAULT ''"),
    ("context_hash", "TEXT DEFAULT ''"),
    ("priority", "INTEGER DEFAULT 0"),
    ("no_cache", "INTEGER DEFAULT 0"),
    ("cache_hit", "INTEGER DEFAULT 0"),
    ("read_files", "TEXT DEFAULT '[]'"),
    ("write_files", "TEXT DEFAULT '[]'"),
    ("target_function", "TEXT DEFAULT ''"),
    ("depends_on", "TEXT DEFAULT '[]'"),
    ("test_command", "TEXT DEFAULT ''"),
    ("preferred_worker", "TEXT DEFAULT ''"),
    ("fencing_token", "INTEGER DEFAULT 0"),
    ("strategy", "TEXT DEFAULT 'direct'"),
    ("attempt_no", "INTEGER DEFAULT 1"),
    ("arch_version", "TEXT DEFAULT 'v1'"),
    ("temperature", "REAL"),
)


class Database:
    """Thread-safe per-operation SQLite WAL connection factory."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    @contextmanager
    def connect(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    def init_schema(self, *, telemetry_init_fn=None) -> None:
        """Create all core Synapse tables, apply additive column migrations, and recover stale runs."""
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            provider_config.init(db)
            artifact_cache_mod.init(db)
            solver_store.init(db)
            planner_mod.init(db)
            if telemetry_init_fn is not None:
                telemetry_init_fn(db)
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS adrs (
                    id INTEGER PRIMARY KEY,
                    project TEXT,
                    version TEXT,
                    title TEXT,
                    decision TEXT,
                    rationale TEXT,
                    alternatives TEXT,
                    revisit_when TEXT,
                    created TEXT
                )
                """
            )
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS worker_usage (
                    day TEXT NOT NULL,
                    worker TEXT NOT NULL,
                    tokens INTEGER DEFAULT 0,
                    calls INTEGER DEFAULT 0,
                    PRIMARY KEY (day, worker)
                )
                """
            )
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY, title TEXT, prompt TEXT, project TEXT,
                    kind TEXT, effort TEXT, selected TEXT DEFAULT '', model TEXT,
                    status TEXT DEFAULT 'queued', created TEXT, updated TEXT,
                    ms INTEGER DEFAULT 0, tokens INTEGER DEFAULT 0,
                    output TEXT DEFAULT '', error TEXT DEFAULT '', reason TEXT DEFAULT '',
                    checks TEXT, lab INTEGER, parent INTEGER REFERENCES tasks(id),
                    evidence TEXT DEFAULT '', scored INTEGER DEFAULT 0,
                    worker TEXT DEFAULT 'local', judge TEXT DEFAULT 'jev',
                    mode TEXT DEFAULT 'async', deadline INTEGER DEFAULT 5,
                    planned TEXT DEFAULT '', revision TEXT DEFAULT 'local',
                    prompt_tokens INTEGER, cached_tokens INTEGER,
                    context TEXT DEFAULT '', context_hash TEXT DEFAULT '',
                    priority INTEGER DEFAULT 0, no_cache INTEGER DEFAULT 0,
                    cache_hit INTEGER DEFAULT 0,
                    read_files TEXT DEFAULT '[]', write_files TEXT DEFAULT '[]',
                    target_function TEXT DEFAULT '', depends_on TEXT DEFAULT '[]',
                    test_command TEXT DEFAULT '', preferred_worker TEXT DEFAULT '',
                    fencing_token INTEGER DEFAULT 0, strategy TEXT DEFAULT 'direct',
                    attempt_no INTEGER DEFAULT 1, arch_version TEXT DEFAULT 'v1',
                    temperature REAL
                )
                """
            )
            columns = {row["name"] for row in db.execute("PRAGMA table_info(tasks)")}
            for name, spec in TASK_COLUMNS:
                if name not in columns:
                    db.execute(f"ALTER TABLE tasks ADD COLUMN {name} {spec}")
            db.execute(
                "UPDATE tasks SET status='failed',error='服务中断，可重新提交',updated=? WHERE status='running'",
                (utc_now(),),
            )
