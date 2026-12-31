"""SQLite persistence for solver attempts, verified experiences, and structured event logs."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from synapse_core.common import truncate_text, utc_now
from synapse_core.solver.errors import classify_error, hash_error, hash_output, parse_worker_signal
from synapse_core.solver.strategies import DEFAULT_STRATEGY_MODE, STRATEGIES, as_dict, mode_policy

EVENT_LEVELS: tuple[str, ...] = ("debug", "info", "warn", "error")
EVENT_RETENTION = 500
ESCALATION_STATUSES: tuple[str, ...] = ("open", "resolved", "dismissed")


def init(db: sqlite3.Connection) -> None:
    """Initialize Synapse V2 solver tables and lightweight indexes (idempotent)."""
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS attempts (
            id INTEGER PRIMARY KEY,
            task_id INTEGER,
            attempt_no INTEGER,
            strategy TEXT,
            worker TEXT,
            model TEXT,
            revision TEXT,
            context_hash TEXT,
            error_type TEXT,
            error_hash TEXT,
            output_hash TEXT,
            checks_passed INTEGER,
            checks_total INTEGER,
            tests_passed INTEGER,
            tests_total INTEGER,
            ms INTEGER,
            tokens INTEGER,
            status TEXT,
            summary TEXT,
            created TEXT
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS escalations (
            id INTEGER PRIMARY KEY,
            fingerprint TEXT UNIQUE,
            project TEXT,
            cluster_key TEXT,
            task_ids TEXT,
            title TEXT,
            status TEXT DEFAULT 'open',
            report TEXT,
            resolution TEXT DEFAULT '',
            created TEXT,
            updated TEXT
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS experiences (
            id INTEGER PRIMARY KEY,
            project TEXT,
            kind TEXT,
            error_type TEXT,
            strategy TEXT,
            model TEXT,
            revision TEXT,
            successes INTEGER DEFAULT 1,
            failures INTEGER DEFAULT 0,
            note TEXT,
            updated TEXT,
            UNIQUE(project, kind, error_type, strategy, model, revision)
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY,
            ts TEXT,
            level TEXT,
            event_type TEXT,
            task_id INTEGER,
            worker TEXT,
            detail TEXT
        )
        """
    )
    db.execute("CREATE INDEX IF NOT EXISTS idx_attempts_task ON attempts(task_id, attempt_no)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_escalations_status ON escalations(status, updated)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_experiences_lookup ON experiences(project, kind, error_type)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_events_task ON events(task_id, id)")


def _auto_check_counts(task_dict: dict[str, Any], output_text: Any) -> tuple[int, int]:
    raw_checks = task_dict.get("checks") or ""
    if not isinstance(raw_checks, str) or not raw_checks.strip():
        return 0, 0
    lines = [line.strip() for line in raw_checks.splitlines() if line.strip()]
    if not lines:
        return 0, 0
    out = output_text if isinstance(output_text, str) else ""
    passed = sum(1 for item in lines if item in out)
    return passed, len(lines)


def list_attempts(db: sqlite3.Connection, task_id: int) -> list[dict[str, Any]]:
    """Return ordered attempt history for a task."""
    rows = db.execute(
        "SELECT * FROM attempts WHERE task_id=? ORDER BY attempt_no ASC, id ASC",
        (int(task_id),),
    ).fetchall()
    return [dict(r) for r in rows]


def record_attempt(
    db: sqlite3.Connection,
    task: Any,
    strategy: str = "direct",
    status: str | None = None,
    error: str | None = None,
    output: str | None = None,
    *,
    error_type: str | None = None,
    worker: str | None = None,
    model: str | None = None,
    revision: str | None = None,
    context_hash: str | None = None,
    checks_passed: int | None = None,
    checks_total: int | None = None,
    tests_passed: int = 0,
    tests_total: int = 0,
    ms: int | None = None,
    tokens: int | None = None,
    summary: str = "",
    attempt_no: int | None = None,
) -> dict[str, Any]:
    """Persist one execution attempt into ``attempts`` with stable error/output hashes."""
    t = as_dict(task)
    if "id" not in t or t["id"] is None:
        raise ValueError("task 必须包含有效的 id")
    task_id = int(t["id"])
    strategy = strategy or "direct"
    if strategy not in STRATEGIES:
        raise ValueError(f"无效的执行策略：{strategy}")

    err_text = (t.get("error") or "") if error is None else (error or "")
    out_text = (t.get("output") or "") if output is None else (output or "")
    eff_status = status if status is not None else (t.get("status") or ("failed" if err_text else "review"))

    sig = parse_worker_signal(out_text)
    if error_type is None:
        if err_text or eff_status in ("failed", "error", "blocked", "escalated") or sig["needs_decomposition"]:
            eff_error_type = classify_error(err_text, out_text)
        else:
            eff_error_type = ""
    else:
        eff_error_type = error_type.strip()

    err_hash = hash_error(err_text, eff_error_type) if (err_text or eff_error_type) else ""
    out_hash = hash_output(out_text)

    if checks_passed is None and checks_total is None:
        cp, ct = _auto_check_counts(t, out_text)
    else:
        cp = max(0, int(checks_passed or 0))
        ct = max(0, int(checks_total or 0))
    tp = max(0, int(tests_passed or 0))
    tt = max(0, int(tests_total or 0))

    if attempt_no is None:
        row = db.execute("SELECT COALESCE(MAX(attempt_no), 0) + 1 FROM attempts WHERE task_id=?", (task_id,)).fetchone()
        eff_attempt_no = int(row[0])
    else:
        eff_attempt_no = int(attempt_no)

    eff_summary = summary.strip() if isinstance(summary, str) else ""
    if not eff_summary:
        if err_text:
            eff_summary = truncate_text(err_text.splitlines()[0], 240)
        elif sig["signal"]:
            eff_summary = truncate_text(f"{sig['signal']}: {sig['reason']}" if sig["reason"] else sig["signal"], 240)
        else:
            eff_summary = f"执行结束（状态：{eff_status}）"

    cursor = db.execute(
        """
        INSERT INTO attempts (
            task_id, attempt_no, strategy, worker, model, revision, context_hash,
            error_type, error_hash, output_hash,
            checks_passed, checks_total, tests_passed, tests_total,
            ms, tokens, status, summary, created
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            task_id,
            eff_attempt_no,
            strategy,
            (t.get("worker") or "") if worker is None else str(worker),
            (t.get("model") or "") if model is None else str(model),
            (t.get("revision") or "") if revision is None else str(revision),
            (t.get("context_hash") or "") if context_hash is None else str(context_hash),
            eff_error_type,
            err_hash,
            out_hash,
            cp,
            ct,
            tp,
            tt,
            max(0, int((t.get("ms") or 0) if ms is None else ms)),
            max(0, int((t.get("tokens") or 0) if tokens is None else tokens)),
            eff_status,
            eff_summary,
            utc_now(),
        ),
    )
    row = db.execute("SELECT * FROM attempts WHERE id=?", (cursor.lastrowid,)).fetchone()
    return dict(row)


def lookup_experience(
    db: sqlite3.Connection,
    project: str,
    kind: str,
    error_type: str,
    exclude_strategies: Any = (),
    model: str = "",
    revision: str = "",
) -> dict[str, Any] | None:
    """Find the best proven untried strategy from ``experiences`` for (project, kind, error_type)."""
    proj = (project or "默认项目").strip() or "默认项目"
    k = (kind or "code").strip() or "code"
    etype = (error_type or "").strip()
    if not etype:
        return None
    excluded = set(exclude_strategies or ())
    rows = db.execute(
        """
        SELECT * FROM experiences
        WHERE project=? AND kind=? AND error_type=? AND successes > failures
        ORDER BY updated DESC, id DESC
        """,
        (proj, k, etype),
    ).fetchall()
    candidates = []
    for row in rows:
        item = dict(row)
        strat = item.get("strategy") or ""
        if strat not in STRATEGIES or strat in excluded:
            continue
        exact_model = 1 if (model and item.get("model") == model and item.get("revision") == revision) else 0
        net = int(item.get("successes") or 0) - int(item.get("failures") or 0)
        total = max(1, int(item.get("successes") or 0) + int(item.get("failures") or 0))
        rate = int(item.get("successes") or 0) / total
        candidates.append((exact_model, net, rate, item.get("updated") or "", item))
    if not candidates:
        return None
    candidates.sort(key=lambda c: (c[0], c[1], c[2], c[3]), reverse=True)
    return candidates[0][4]


def _resolve_prior_error_type(db: sqlite3.Connection, task_dict: dict[str, Any]) -> str:
    task_id = task_dict.get("id")
    if task_id is not None:
        row = db.execute(
            """
            SELECT error_type FROM attempts
            WHERE task_id=? AND COALESCE(error_type, '') != ''
            ORDER BY attempt_no DESC, id DESC LIMIT 1
            """,
            (int(task_id),),
        ).fetchone()
        if row and row["error_type"]:
            return row["error_type"]

    parent_id = task_dict.get("parent")
    if parent_id is not None:
        row = db.execute(
            """
            SELECT error_type FROM attempts
            WHERE task_id=? AND COALESCE(error_type, '') != ''
            ORDER BY attempt_no DESC, id DESC LIMIT 1
            """,
            (int(parent_id),),
        ).fetchone()
        if row and row["error_type"]:
            return row["error_type"]
        has_tasks = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tasks'").fetchone()
        if has_tasks:
            prow = db.execute("SELECT error, output FROM tasks WHERE id=?", (int(parent_id),)).fetchone()
            if prow and (prow["error"] or ""):
                return classify_error(prow["error"], prow["output"] or "")

    if task_dict.get("error"):
        return classify_error(task_dict["error"], task_dict.get("output") or "")
    return ""


def record_experience(
    db: sqlite3.Connection,
    task: Any,
    strategy: str,
    succeeded: bool = True,
    note: str = "",
    error_type: str | None = None,
) -> dict[str, Any] | None:
    """Update ``experiences`` when a strategy resolves (or fails on) a previously failed task."""
    if strategy not in STRATEGIES:
        raise ValueError(f"无效的执行策略：{strategy}")
    t = as_dict(task)
    status = t.get("status")
    if succeeded and status is not None and status != "" and status != "passed":
        return None
    if t.get("lab"):
        return None

    etype = (error_type or "").strip() or _resolve_prior_error_type(db, t)
    if not etype:
        return None

    project = (t.get("project") or "默认项目").strip() or "默认项目"
    kind = (t.get("kind") or "code").strip() or "code"
    model = (t.get("model") or "").strip()
    revision = (t.get("revision") or "").strip()
    clean_note = truncate_text(note.strip() if isinstance(note, str) else "", 400)
    stamp = utc_now()

    if succeeded:
        db.execute(
            """
            INSERT INTO experiences (
                project, kind, error_type, strategy, model, revision,
                successes, failures, note, updated
            ) VALUES (?,?,?,?,?,?,1,0,?,?)
            ON CONFLICT(project, kind, error_type, strategy, model, revision) DO UPDATE SET
                successes = experiences.successes + 1,
                note = CASE WHEN excluded.note != '' THEN excluded.note ELSE experiences.note END,
                updated = excluded.updated
            """,
            (project, kind, etype, strategy, model, revision, clean_note, stamp),
        )
    else:
        db.execute(
            """
            INSERT INTO experiences (
                project, kind, error_type, strategy, model, revision,
                successes, failures, note, updated
            ) VALUES (?,?,?,?,?,?,0,1,?,?)
            ON CONFLICT(project, kind, error_type, strategy, model, revision) DO UPDATE SET
                failures = experiences.failures + 1,
                note = CASE WHEN excluded.note != '' THEN excluded.note ELSE experiences.note END,
                updated = excluded.updated
            """,
            (project, kind, etype, strategy, model, revision, clean_note, stamp),
        )

    row = db.execute(
        """
        SELECT * FROM experiences
        WHERE project=? AND kind=? AND error_type=? AND strategy=? AND model=? AND revision=?
        """,
        (project, kind, etype, strategy, model, revision),
    ).fetchone()
    return dict(row) if row else None


def log_event(
    db: sqlite3.Connection,
    event_type: str,
    detail: Any = "",
    level: str = "info",
    task_id: int | None = None,
    worker: str = "",
    max_rows: int = EVENT_RETENTION,
) -> dict[str, Any]:
    """Append a structured event into ``events`` and trim rows beyond ``max_rows``."""
    etype = event_type.strip() if isinstance(event_type, str) else ""
    if not etype:
        raise ValueError("event_type 不能为空")
    lvl = (level or "info").strip().lower()
    if lvl == "warning":
        lvl = "warn"
    if lvl not in EVENT_LEVELS:
        raise ValueError(f"无效的事件级别：{level}")
    detail_text = json.dumps(detail, ensure_ascii=False) if isinstance(detail, (dict, list)) else str(detail or "")
    detail_text = truncate_text(detail_text, 2000)
    tid = int(task_id) if task_id is not None else None
    w = str(worker or "").strip()

    cursor = db.execute(
        "INSERT INTO events (ts, level, event_type, task_id, worker, detail) VALUES (?,?,?,?,?,?)",
        (utc_now(), lvl, etype, tid, w, detail_text),
    )
    if max_rows and int(max_rows) > 0:
        cutoff = db.execute("SELECT id FROM events ORDER BY id DESC LIMIT 1 OFFSET ?", (int(max_rows),)).fetchone()
        if cutoff is not None:
            db.execute("DELETE FROM events WHERE id <= ?", (cutoff[0],))

    row = db.execute("SELECT * FROM events WHERE id=?", (cursor.lastrowid,)).fetchone()
    return dict(row)


def recent_events(
    db: sqlite3.Connection,
    limit: int = 50,
    task_id: int | None = None,
    level: str | None = None,
    event_type: str | None = None,
) -> list[dict[str, Any]]:
    """Return newest structured events matching optional filters."""
    clauses = []
    params: list[Any] = []
    if task_id is not None:
        clauses.append("task_id=?")
        params.append(int(task_id))
    if level:
        lvl = level.strip().lower()
        if lvl == "warning":
            lvl = "warn"
        clauses.append("level=?")
        params.append(lvl)
    if event_type:
        clauses.append("event_type=?")
        params.append(event_type.strip())
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    lim = max(1, min(int(limit or 50), EVENT_RETENTION))
    rows = db.execute(f"SELECT * FROM events {where} ORDER BY id DESC LIMIT ?", (*params, lim)).fetchall()
    return [dict(r) for r in rows]


def snapshot(db: sqlite3.Connection, strategy_mode: str = DEFAULT_STRATEGY_MODE) -> dict[str, Any]:
    """Return lightweight solver metrics summary for ``Engine.state()`` and Dashboard."""
    policy = mode_policy(strategy_mode)
    open_esc = db.execute("SELECT count(*) FROM escalations WHERE status='open'").fetchone()[0]
    total_attempts = db.execute("SELECT count(*) FROM attempts").fetchone()[0]
    exp_count = db.execute("SELECT count(*) FROM experiences WHERE successes > failures").fetchone()[0]
    ev_count = db.execute("SELECT count(*) FROM events").fetchone()[0]
    return {
        "strategy_mode": policy["mode"],
        "policy": policy,
        "open_escalations": int(open_esc),
        "total_attempts": int(total_attempts),
        "experiences_count": int(exp_count),
        "events_count": int(ev_count),
    }
